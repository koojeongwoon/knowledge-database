"""Opt-in source inspection. No repair, delete or owner reassignment during inspection."""

from collections import Counter

from src.core.config import EMBEDDING_PROVIDER
from src.core.storage.versions import content_hash
from src.library import releases
from src.library.catalog import visibility
from src.library.notes import attachments, checked_path
from src.wiki.domain.parser import split_metadata


def queue_status(ws):
    jobs = ws.queue.list_jobs()
    for job in jobs:
        message = (job.pop("last_error", None) or "").lower()
        category = None
        if job["status"] == "failed":
            if any(s in message for s in ("credential", "403", "unauthorized", "accessdenied", "permission")):
                category = "접근 권한 확인"
            elif any(s in message for s in ("embedding", "broker", "임베딩")):
                category = "검색 모델 연결 확인"
            elif any(s in message for s in ("storage", "503", "저장소")):
                category = "저장소 연결 확인"
            else:
                category = "원본과 색인 작업 로그 확인"
        job["reason"] = category
    stats = ws.one(
        """
        SELECT count(*) AS total,count(*) FILTER(WHERE c.content_hash=d.content_hash) AS indexed,
               count(*) FILTER(WHERE c.archived_at IS NOT NULL) AS archived
        FROM knowledge_library_catalog c LEFT JOIN knowledge_live_documents d
        ON c.file_path=d.file_path AND c.owner_id=d.owner_id AND d.chunk_index=0 WHERE c.owner_id=%s
    """,
        (ws.owner,),
    )
    return {"jobs": jobs, "stats": stats, "configured": ws.configured, "provider": EMBEDDING_PROVIDER}


def inspect(ws, after="", limit=30):
    storage = ws.storage
    originals = set()
    for root in ("qa", "topics"):
        for path in storage.list_files(root, "*.md"):
            originals.add(checked_path(path))
    current = {
        row["file_path"]: row
        for row in ws.rows(
            """
        SELECT c.file_path,c.archived_at,c.content_hash AS catalog_hash,d.content_hash AS index_hash,
               d.visibility AS index_visibility
        FROM knowledge_library_catalog c LEFT JOIN knowledge_documents d
          ON d.owner_id=c.owner_id AND d.file_path=c.file_path AND d.chunk_index=0
        WHERE c.owner_id=%s
    """,
            (ws.owner,),
        )
    }
    paths = sorted(p for p in originals | current.keys() if p > after)
    rows = []
    for path in paths[:limit]:
        info = current.get(path, {})
        entry = {
            "path": path,
            "index_hash": info.get("index_hash"),
            "archived": bool(info.get("archived_at")),
            "issues": [],
            "can_index": False,
        }
        rows.append(entry)
        if path not in originals:
            entry["issues"].append("not_listed")
            continue
        try:
            text = storage.read_text(path)
            meta, _ = split_metadata(text)
        except (UnicodeDecodeError, ValueError):
            entry["issues"].append("invalid")
            continue
        except (ConnectionError, FileNotFoundError):
            entry["issues"].append("read_failed")
            continue
        digest = content_hash(text)
        entry.update(hash=digest, visibility=visibility(path, meta), title=meta.get("title") or path)
        if path.startswith("topics/") and meta.get("visibility") not in ("private", "public"):
            entry["issues"].append("unspecified")
        if entry["visibility"] == "public":
            entry["issues"].append("public_review")
        if not info.get("index_hash"):
            entry["issues"].append("unindexed")
        elif info["index_hash"] != digest:
            entry["issues"].append("changed")
        elif info.get("index_visibility") != entry["visibility"]:
            entry["issues"].append("visibility_changed")
        if info.get("catalog_hash") and info["catalog_hash"] != digest:
            entry["issues"].append("catalog_changed")
        if not entry["archived"]:
            entry["can_index"] = True
        for asset in attachments(path, text).values():
            if not storage.exists(asset):
                entry["issues"].append("asset_missing")
                break
    # Only check matching originals actually read from this owner's credentials.
    # Never return content or paths from another account.
    matched = {
        r["file_path"]: r["content_hash"]
        for r in ws.rows(
            """
        SELECT file_path,content_hash FROM knowledge_documents
        WHERE owner_id='SYSTEM' AND chunk_index=0 AND file_path=ANY(%s)
    """,
            (paths[:limit],),
        )
    }
    for item in rows:
        if item.get("hash") and matched.get(item["path"]) == item["hash"]:
            item["issues"].append("system_match")
    return {
        "total": len(originals | current.keys()),
        "rows": rows,
        "next": paths[limit - 1] if len(paths) > limit else None,
        "counts": dict(Counter(i for row in rows for i in row["issues"])),
    }


def verify_releases(ws):
    checks = []
    for item in releases.listing(ws)["releases"]:
        row = releases._release(ws, item["release_id"])
        try:
            releases.inspect(ws, row)
            checks.append({**item, "verified": True})
        except (ValueError, FileNotFoundError) as exc:
            checks.append({**item, "verified": False, "error": str(exc)})
    return {"releases": checks}
