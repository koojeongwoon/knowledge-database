from functools import lru_cache
from hashlib import sha256
from html import escape
import os
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter, Cookie
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from src.settings.oauth_session import OAuthSessionError, OAuthSessionExpired


# This is the only site map. Child pages inherit the active section.
SECTIONS = (
    ("/dashboard", "홈", "M3 10 12 3l9 7v10H15v-6H9v6H3Z"),
    (
        "/documents",
        "내 지식",
        "M4 3h13a2 2 0 0 1 2 2v16H6a3 3 0 0 1-3-3V5a2 2 0 0 1 2-2M4 17h15M9 3v8l3-2 3 2V3",
    ),
    ("/inbox", "수집함", "M3 13 6 5h12l3 8v6H3Zm0 0h5l1 3h6l1-3h5"),
    ("/review", "검토함", "M20 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h9M8 11l4 4L21 5"),
    ("/learning", "학습", "M2 9l10-5 10 5-10 5ZM6 11v6q6 5 12 0v-6M22 9v7"),
    ("/baselines", "업무 기준본", "M5 3h10l4 4v14H5ZM15 3v5h4m-10 6 2 2 4-5"),
    ("/search-feedback", "검색 평가", "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0ZM15 15l6 6M7 10l2 2 4-4"),
    (
        "/settings",
        "설정",
        "M3 7h8m4 0h6M3 17h3m4 0h11M15 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0ZM10 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0Z",
    ),
)
PAGES = {
    "/settings": "index.html",
    "/settings/edit": "edit.html",
    "/dashboard": "dashboard.html",
    "/settings/keys": "keys.html",
    "/settings/data": "data.html",
    "/documents": "documents.html",
    "/inbox": "inbox.html",
    "/learning": "learning.html",
    "/review": "review.html",
    "/baselines": "baselines.html",
    "/search-feedback": "feedback.html",
    "/search-feedback/{search_id}": "search-graph.html",
}


def _navigation(filename):
    page = next(path for path, name in PAGES.items() if name == filename)
    links = []
    current = ""
    for path, label, icon in SECTIONS:
        active = page == path or page.startswith(path + "/")
        if active:
            current = label
        marker = ' aria-current="page"' if active else ""
        links.append(
            f'<a href="{path}"{marker}><svg viewBox="0 0 24 24" aria-hidden="true">'
            f'<path d="{icon}"/></svg>{label}</a>'
        )
    return f"""
      <a class="skip-content" href="#main">본문 바로가기</a>
      <aside class="rail">
        <div class="brand-row">
          <a class="brand" href="/dashboard" aria-label="Knowledge 홈">
            <svg viewBox="0 0 36 36" aria-hidden="true"><rect width="36" height="36" rx="10" fill="#155b48"/>
              <path d="M8 8l9 3v17l-9-4zM19 11l9-3v16l-9 4z" fill="#fff"/>
              <path d="M21 6h5v12l-2.5-2-2.5 2z" fill="#f1be64"/></svg>Knowledge
          </a>
          <button id="menu-toggle" aria-expanded="false" aria-controls="menu" type="button">
            {current} <span>전체 메뉴</span><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16"/></svg>
          </button>
        </div>
        <div id="menu">
          <nav aria-label="전체 메뉴">{"".join(links)}</nav>
          <div class="rail-foot">
            <button type="button" id="logout-button"><svg viewBox="0 0 24 24" aria-hidden="true">
              <path d="M11 4H4v16h7m-1-8h11m-4-4 4 4-4 4"/></svg>로그아웃</button>
          </div>
        </div>
      </aside>
    """


@lru_cache(maxsize=8)
def _asset_version(path: Path) -> str:
    # Static files are immutable for the lifetime of a server image.
    return sha256(path.read_bytes()).hexdigest()[:12]


def render_page(static_dir, filename):
    source = (static_dir / filename).read_text(encoding="utf-8")
    if filename == "documents.html":
        # The mode controls and the search script must be from the same
        # release even when a browser has the previous assets cached.
        for asset in ("documents.js", "documents.css"):
            url = f"/settings/assets/{asset}"
            source = source.replace(f'"{url}"', f'"{url}?v={_asset_version(static_dir / asset)}"')
    if filename == "keys.html":
        host = os.getenv("MCP_PUBLIC_HOST", "").strip() or "mcp.lynply.com"
        source = source.replace("{{mcp_endpoint}}", escape(f"https://{host}/mcp"))
    shared = (
        '<link rel="stylesheet" href="/settings/assets/shell.css">'
        '<script defer src="/settings/assets/shell.js"></script>'
    )
    return (
        source.replace("</head>", shared + "</head>", 1)
        .replace("<body>", '<body class="workspace">' + _navigation(filename), 1)
        .replace("<main ", '<main id="main" tabindex="-1" ', 1)
    )


def create_page_router(
    static_dir: Path,
    session_store_factory: Callable[[], Any],
    session_cookie: str,
) -> APIRouter:
    router = APIRouter()

    async def protected_page(filename: str, session_token: Optional[str]):
        if not session_token:
            return RedirectResponse("/login", status_code=302)
        try:
            await session_store_factory().resolve(session_token)
        except OAuthSessionExpired:
            response = RedirectResponse("/login", status_code=302)
            response.delete_cookie(session_cookie, path="/")
            return response
        except OAuthSessionError:
            return HTMLResponse(
                "인증 서비스를 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.",
                status_code=503,
                headers={"Retry-After": "5", "Cache-Control": "no-store"},
            )
        return HTMLResponse(render_page(static_dir, filename), headers={"Cache-Control": "private, no-store"})

    def page_route(filename: str):
        async def route(knowledge_session: Optional[str] = Cookie(default=None)):
            return await protected_page(filename, knowledge_session)

        return route

    for path, filename in PAGES.items():
        router.add_api_route(
            path, page_route(filename), methods=["GET"], response_class=HTMLResponse, include_in_schema=False
        )

    def asset_route(filename: str, media_type: str, binary: bool = False):
        def route():
            path = static_dir / filename
            content = path.read_bytes() if binary else path.read_text(encoding="utf-8")
            return Response(content, media_type=media_type)

        return route

    assets = {
        "settings.css": "text/css",
        "settings.js": "application/javascript",
        "edit.js": "application/javascript",
        "settings-view.css": "text/css",
        "feedback.js": "application/javascript",
        "feedback.css": "text/css",
        "search-graph.js": "application/javascript",
        "search-graph.css": "text/css",
        "cytoscape-3.34.0.min.js": "application/javascript",
        "dashboard.js": "application/javascript",
        "dashboard.css": "text/css",
        "documents.js": "application/javascript",
        "documents.css": "text/css",
        "inbox.js": "application/javascript",
        "inbox.css": "text/css",
        "learning.js": "application/javascript",
        "learning.css": "text/css",
    }
    for name in ("shell", "keys", "review", "baselines", "data", "study", "reader"):
        assets[f"{name}.js"] = "application/javascript"
    assets["shell.css"] = "text/css"
    for filename, media_type in assets.items():
        router.add_api_route(
            f"/settings/assets/{filename}",
            asset_route(filename, media_type, binary=filename == "cytoscape-3.34.0.min.js"),
            methods=["GET"],
            include_in_schema=False,
        )
    return router
