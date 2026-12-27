"""Authenticated, owner-scoped end points for the daily workspace."""

import logging
import mimetypes
from datetime import date
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from src.api.exceptions import (
    DatabaseException,
    StorageOperationException,
    WikiBaseException,
)
from src.core.config import current_user_config
from src.core.storage.versions import WriteConflict
from src.library import catalog, notes
from src.library.workspace import StorageSetupRequired, runtime

logger = logging.getLogger(__name__)
Short = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=210, pattern=r"^[^\r\n]+$")
]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
Path = Annotated[str, StringConstraints(min_length=4, max_length=512)]
Digest = Annotated[str, StringConstraints(pattern="^[a-f0-9]{64}$")]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoteFields(Payload):
    title: Short | None = None
    description: str = Field(default="", max_length=4000)
    body: str | None = Field(default=None, max_length=2_097_152)
    tags: list[Short] = Field(default_factory=list, max_length=60)
    aliases: list[Short] = Field(default_factory=list, max_length=60)
    sources: list[Reference] = Field(default_factory=list, max_length=60)
    conclusion: str = Field(default="", max_length=8000)
    conditions: str = Field(default="", max_length=8000)
    exceptions: str = Field(default="", max_length=8000)
    counter_evidence: str = Field(default="", max_length=8000)
    expires_on: date | None = None
    reviewed_on: date | None = None
    supersedes: list[Path] = Field(default_factory=list, max_length=60)
    references: list[Reference] = Field(default_factory=list, max_length=60)


class NewNote(NoteFields):
    request_id: str = Field(min_length=1, max_length=120)
    title: Short
    body: str = Field(min_length=1, max_length=2_097_152)
    topic_name: Short | None = None
    topic_update_text: str | None = Field(default=None, max_length=100_000)


class Revision(Payload):
    path: Path
    expected: Digest


class EditNote(NoteFields, Revision):
    visibility: Literal["public", "private"] = "private"
    confirm_public: bool = False


class RestoreNote(Revision):
    version_id: int = Field(gt=0)
    confirm_public: bool = False


class ArchiveNote(Revision):
    archived: bool


class Paths(Payload):
    paths: list[Path] = Field(min_length=1, max_length=100)


def download(name, data, *, image=False):
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    inline = image and mime in {"image/png", "image/webp", "image/jpeg", "image/gif", "image/avif"}
    return Response(
        data,
        media_type=mime if inline else "application/octet-stream",
        headers={
            "Content-Disposition": ("inline" if inline else "attachment")
            + "; filename*=UTF-8''"
            + quote(name, safe=""),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


def _error(exc):
    cause = exc
    while isinstance(cause, (StorageOperationException, DatabaseException)) and cause.__cause__ is not None:
        cause = cause.__cause__
    if isinstance(cause, StorageSetupRequired):
        return HTTPException(409, str(cause), headers={"X-Knowledge-Setup": "storage"})
    if isinstance(cause, WriteConflict):
        return HTTPException(409, str(cause))
    if isinstance(cause, (FileNotFoundError, KeyError)):
        return HTTPException(404, "해당 자료를 찾지 못했습니다. 원본 위치를 확인해 주세요.")
    if isinstance(cause, PermissionError):
        return HTTPException(403, "이 자료에 접근할 수 없습니다.")
    if isinstance(cause, UnicodeDecodeError):
        return HTTPException(422, "UTF-8 텍스트를 읽을 수 없습니다.")
    if isinstance(cause, ValueError):
        return HTTPException(422, str(cause))
    logger.warning("Workspace unavailable (%s)", type(cause).__name__)
    if isinstance(cause, ConnectionError) or isinstance(exc, StorageOperationException):
        return HTTPException(503, "저장소에 연결하지 못했습니다. 설정에서 연결과 권한을 확인해 주세요.")
    if isinstance(exc, DatabaseException):
        return HTTPException(
            503, "처리 상태를 확인하지 못했습니다. 저장 요청은 같은 내용으로 다시 시도해 주세요."
        )
    if isinstance(exc, WikiBaseException):
        return HTTPException(422, "요청을 처리하지 못했습니다. 항목의 상태와 입력을 확인해 주세요.")
    return HTTPException(503, "서비스에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.")


def create_library_router(authenticate, factory=runtime):
    router = APIRouter(prefix="/api/library")

    async def session(
        response: Response,
        authorization: str | None = Header(default=None),
        knowledge_session: str | None = Cookie(default=None),
    ):
        owner = await authenticate(authorization, knowledge_session)
        if not owner or owner == "SYSTEM":
            raise HTTPException(403, "개인 계정으로 로그인해 주세요.")
        response.headers["Cache-Control"] = "private, no-store"
        ws = None
        token = None
        try:
            ws = await run_in_threadpool(factory, owner)
            token = current_user_config.set(ws.config)
            yield ws
        except HTTPException:
            raise
        except Exception as exc:
            from fastapi.exceptions import RequestValidationError

            if isinstance(exc, RequestValidationError):
                raise
            raise _error(exc) from exc
        finally:
            if token is not None:
                current_user_config.reset(token)
            if ws:
                ws.db.close()

    @router.get("/home")
    def home(ws=Depends(session)):
        return catalog.home(ws)

    @router.get("/search")
    def search(
        q: str = Query("", max_length=300),
        scope: Literal["mine", "shared", "archive", "storage"] = "mine",
        section: Literal["all", "qa", "topics"] = "all",
        page: int | None = Query(None, ge=1, le=1000000),
        cursor: str | None = Query(None, min_length=1, max_length=4096),
        include_total: bool | None = None,
        size: int = Query(20, ge=1, le=50),
        semantic: bool = False,
        ws=Depends(session),
    ):
        return catalog.search(
            ws, query=q, scope=scope, section=section, page=page, size=size, semantic=semantic,
            cursor=cursor, include_total=include_total,
        )

    @router.get("/search/count")
    def count_search(
        q: str = Query("", max_length=300),
        scope: Literal["mine", "shared", "archive", "storage"] = "mine",
        section: Literal["all", "qa", "topics"] = "all",
        semantic: bool = False,
        ws=Depends(session),
    ):
        return catalog.search(ws, query=q, scope=scope, section=section, semantic=semantic, count_only=True)

    @router.get("/graph")
    def graph(ws=Depends(session)):
        return catalog.graph(ws)

    @router.get("/shared/{shared_id}")
    def shared(shared_id: int, ws=Depends(session)):
        return catalog.shared_document(ws, shared_id)

    @router.get("/note")
    def get_note(path: Path, preview: bool = False, ws=Depends(session)):
        return notes.load_note(ws, path, opened=not preview)

    @router.post("/note", status_code=201)
    def new_note(payload: NewNote, ws=Depends(session)):
        if bool(payload.topic_name) != bool((payload.topic_update_text or "").strip()):
            raise ValueError("토픽 이름과 추가할 문구를 함께 입력하세요.")
        return notes.create(ws, payload.model_dump(mode="json"))

    @router.put("/note")
    def update(payload: EditNote, ws=Depends(session)):
        values = payload.model_dump(
            mode="json", exclude_unset=True, exclude={"path", "expected", "confirm_public"}
        )
        if any(k in values and not values[k] for k in ("body", "title")):
            raise ValueError("제목과 본문을 입력하세요.")
        return notes.edit(ws, payload.path, payload.expected, values, confirm_public=payload.confirm_public)

    @router.get("/compare")
    def compare(path: Path, version_id: int, ws=Depends(session)):
        return notes.compare(ws, path, version_id)

    @router.post("/restore")
    def restore(payload: RestoreNote, ws=Depends(session)):
        return notes.restore(ws, **payload.model_dump())

    @router.post("/archive")
    def archive(payload: ArchiveNote, ws=Depends(session)):
        return notes.archive(ws, **payload.model_dump())

    @router.post("/reindex")
    def reindex(payload: Paths, ws=Depends(session)):
        return notes.reindex(ws, payload.paths)

    @router.get("/asset")
    def asset(path: Path, name: str, preview: bool = False, ws=Depends(session)):
        return download(name, notes.asset(ws, path, name), image=preview)

    from src.settings.web_baselines import add_baseline_routes
    from src.settings.web_maintenance import add_maintenance_routes
    from src.settings.web_review import add_review_routes

    add_maintenance_routes(router, session)
    add_review_routes(router, session)
    add_baseline_routes(router, session)
    return router
