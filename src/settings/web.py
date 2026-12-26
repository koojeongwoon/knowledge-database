import os
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import jwt
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from src.api.middleware import _validate_api_key_cached
from src.api_keys.auth import verify_auth_token
from src.api_keys.service import ApiKeyService
from src.settings.service import SettingsEncryptionError, UserSettingsService
from src.settings.documents import DocumentBrowserService
from src.settings.inbox import InboxService, MAX_UPLOAD_BYTES
from src.retrieval.feedback import SearchFeedbackService
from src.core.database.factory import DatabaseManager
from src.learning.application.dashboard import LearningDashboardService
from src.learning.infrastructure.dashboard_repository import LearningDashboardRepository
from src.settings.oauth_session import (
    OAuthSessionError,
    OAuthSessionExpired,
    session_store,
)
from src.settings.web_embeddings import create_embedding_router
from src.settings.web_auth import create_auth_router
from src.settings.web_api_keys import create_api_key_router
from src.settings.web_configuration import create_configuration_router
from src.settings.web_content import create_content_router
from src.settings.web_feedback import create_feedback_router
from src.settings.web_learning import create_learning_router
from src.settings.web_library import create_library_router
from src.settings.web_pages import create_page_router
from src.settings.web_dispatcher import SettingsPathDispatcher as SettingsPathDispatcher
from src.core.storage.factory import invalidate_storage_cache
from src.users.service import VerifiedUserIdentity

STATIC_DIR = Path(__file__).resolve().parent / "static"
settings_app = FastAPI(title="LLM-Wiki Settings", docs_url=None, redoc_url=None)

# Bearer clients may call the API from other origins. Browser sessions are same-origin.
settings_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

SESSION_COOKIE = "knowledge_session"


@settings_app.middleware("http")
async def protect_cookie_writes(request: Request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.cookies.get(SESSION_COOKIE):
        origin = request.headers.get("origin")
        if origin:
            try:
                source = urlsplit(origin)
                same_host = (source.netloc.lower() == request.headers.get("host", "").lower()
                             and source.scheme in ("https", "http"))
            except ValueError:
                same_host = False
            if not same_host or request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail":"현재 지식베이스 화면에서 다시 요청해 주세요."}, status_code=403)
    return await call_next(request)


async def _authenticated_user(authorization: Optional[str], session_token: Optional[str] = None) -> str:
    if session_token:
        try:
            token_set = await session_store().resolve(session_token)
            return ApiKeyService().get_or_create_user(_session_identity(token_set))
        except OAuthSessionExpired as exc:
            raise HTTPException(status_code=401, detail="로그인 세션이 만료되었습니다.") from exc
        except OAuthSessionError as exc:
            raise HTTPException(
                status_code=503,
                detail="인증 서비스를 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.",
                headers={"Retry-After": "5"},
            ) from exc
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
    result = await _validate_api_key_cached(authorization.split(" ", 1)[1].strip())
    if not result:
        raise HTTPException(status_code=401, detail="유효하지 않거나 만료된 API Key입니다.")
    return result.get("user_id", "SYSTEM")


def _session_identity(token_set) -> VerifiedUserIdentity:
    return VerifiedUserIdentity(
        issuer=token_set.issuer,
        tenant_id=token_set.tenant_id,
        subject_id=token_set.auth_id,
        email=token_set.email,
        name=token_set.name or None,
        user_version=token_set.user_version,
    )


async def _authenticated_auth_id(authorization: Optional[str], session_token: Optional[str] = None) -> VerifiedUserIdentity:
    if session_token:
        try:
            return _session_identity(await session_store().resolve(session_token))
        except OAuthSessionExpired as exc:
            raise HTTPException(status_code=401, detail="로그인 세션이 만료되었습니다.") from exc
        except OAuthSessionError as exc:
            raise HTTPException(
                status_code=503,
                detail="인증 서비스를 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.",
                headers={"Retry-After": "5"},
            ) from exc
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="인증서버 로그인 토큰이 필요합니다.")
    try:
        claims = verify_auth_token(authorization.split(" ", 1)[1].strip())
        return VerifiedUserIdentity.from_claims(claims)
    except (jwt.PyJWTError, KeyError) as exc:
        raise HTTPException(status_code=401, detail="유효하지 않은 인증서버 로그인 토큰입니다.") from exc


@settings_app.get("/", include_in_schema=False)
def root(request: Request):
    settings_host = request.headers.get("host", "").split(":", 1)[0].lower()
    if settings_host and settings_host == os.getenv("SETTINGS_PUBLIC_HOST", "").lower():
        return RedirectResponse("/login", status_code=302)
    return {"service": "LLM-Wiki MCP Server", "status": "ok",
            "mcp_endpoint": "/mcp", "settings_url": "/settings"}


@settings_app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok"}


settings_app.include_router(create_auth_router(lambda: session_store(), SESSION_COOKIE))
settings_app.include_router(create_page_router(STATIC_DIR, lambda: session_store(), SESSION_COOKIE))
settings_app.include_router(create_library_router(
    lambda authorization, session_token: _authenticated_user(authorization, session_token),
))
settings_app.include_router(create_content_router(
    lambda authorization, session_token: _authenticated_user(authorization, session_token),
    lambda owner_id: InboxService(owner_id),
    lambda owner_id: DocumentBrowserService(owner_id),
    MAX_UPLOAD_BYTES,
))
settings_app.include_router(create_learning_router(
    lambda authorization, session_token: _authenticated_user(authorization, session_token),
    lambda: DatabaseManager(),
    lambda db_manager: LearningDashboardService(LearningDashboardRepository(db_manager)),
))
settings_app.include_router(create_feedback_router(
    lambda authorization, session_token: _authenticated_user(authorization, session_token),
    lambda: SearchFeedbackService(),
))
settings_app.include_router(create_configuration_router(
    lambda authorization, session_token: _authenticated_user(authorization, session_token),
    lambda: UserSettingsService(),
    lambda owner_id: invalidate_storage_cache(owner_id),
    SettingsEncryptionError,
))
settings_app.include_router(create_api_key_router(
    lambda authorization, session_token: _authenticated_auth_id(authorization, session_token),
    lambda: ApiKeyService(),
))


settings_app.include_router(create_embedding_router(_authenticated_user))
