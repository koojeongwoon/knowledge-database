"""Read, edit, restore and archive Markdown with an explicit expected source revision."""

import posixpath
import re
from datetime import datetime, timezone
from difflib import unified_diff

from src.core.storage.versions import WriteConflict, content_hash, read_version
from src.library.catalog import _JOINS, _STATE, graph, visibility
from src.retrieval.feedback import document_activity
from src.settings.documents import normalize_document_path
from src.wiki.domain.parser import parse_markdown_content, split_metadata
from src.wiki.domain.synthesis import markdown
from src.wiki.library_repository import (
    check_projection,
    project_document,
    projection_hash,
    remember,
)


def checked_path(path):
    normalized = normalize_document_path(path)
    if path != normalized or len(path) > 512 or any(ord(ch) < 32 for ch in path):
        raise ValueError("원본 문서 경로를 확인해 주세요.")
    return path


def attachments(path, text):
    names = re.findall(r"!?\[\[assets/([^\]/\\|#\n]+)(?:\|[^\]\n]*)?\]\]", text)
    names.extend(re.findall(r"!?\[[^\]\n]*\]\((?:\./)?assets/([^/\\\n)]+)\)", text))
    return {
        name: posixpath.join(posixpath.dirname(path), "assets", name)
        for name in dict.fromkeys(names)
        if name.strip() not in ("", ".", "..") and all(ord(c) >= 32 for c in name)
    }


def changes(before, after, left="이전", right="현재"):
    return list(
        unified_diff(before.splitlines(), after.splitlines(), fromfile=left, tofile=right, lineterm="")
    )


def verify(text, expected):
    if content_hash(text) != expected:
        raise WriteConflict(
            "다른 변경이 먼저 저장됐습니다. 입력한 내용을 복사한 뒤 최신 문서를 다시 열어 주세요."
        )


def load_note(ws, path, *, opened=True):
    path = checked_path(path)
    observed = projection_hash(ws.db, ws.owner, path)
    text = ws.storage.read_text(path)
    parsed = parse_markdown_content(text)
    metadata = parsed["frontmatter"]
    with ws.db.transaction() as cur:
        check_projection(cur, ws.owner, path, observed, parsed["content_hash"])
        project_document(cur, ws.owner, path, text, opened=opened)
    note = ws.one(
        f"""
        SELECT c.title,c.opened_at,c.updated_at,c.archived_at,{_STATE}
        FROM knowledge_library_catalog c {_JOINS} WHERE c.owner_id=%s AND c.file_path=%s
    """,
        (ws.owner, path),
    )
    with ws.db.cursor() as cur:
        activity = document_activity(cur, ws.owner, path)
    history = ws.rows(
        """
        SELECT id,created_at,reason,content_hash FROM knowledge_note_versions
        WHERE owner_id=%s AND file_path=%s ORDER BY id DESC
    """,
        (ws.owner, path),
    )
    baselines = ws.rows(
        """
        SELECT DISTINCT r.release_id,r.name,r.version,r.status,b.content_hash,
            (SELECT jsonb_agg(jsonb_build_object('project',u.project,'task',u.task,'tests',u.tests))
             FROM knowledge_baseline_uses u WHERE u.owner_id=r.owner_id AND u.release_id=r.release_id) AS uses,
            (SELECT jsonb_agg(DISTINCT x.destination) FROM knowledge_baseline_exports x
             WHERE x.owner_id=r.owner_id AND x.release_id=r.release_id AND b.file_path=ANY(x.document_paths)) AS destinations
        FROM knowledge_baseline_documents b JOIN knowledge_baseline_releases r USING(owner_id,release_id)
        WHERE b.owner_id=%s AND b.file_path=%s AND b.chunk_index=0
    """,
        (ws.owner, path),
    )
    replaced = ws.rows(
        """SELECT item_key AS older,note AS newer FROM knowledge_review_decisions
                          WHERE kind='replacement' AND owner_id=%s AND (item_key=%s OR note=%s)""",
        (ws.owner, path, path),
    )
    try:
        _, body = split_metadata(text)
        editable = True
    except ValueError:
        body, editable = text, False
    return {
        **note,
        "path": path,
        "metadata": metadata,
        "body": body,
        "read_only": not editable,
        "visibility": visibility(path, metadata),
        "content_hash": parsed["content_hash"],
        "attachments": list(attachments(path, body)),
        "versions": history,
        "activity": activity,
        "baselines": baselines,
        "relations": graph(ws, path),
        "replacements": replaced,
    }


def create(ws, data):
    extra = {
        key: value
        for key, value in data.items()
        if key
        in {
            "aliases",
            "sources",
            "conclusion",
            "conditions",
            "exceptions",
            "counter_evidence",
            "expires_on",
            "reviewed_on",
            "supersedes",
            "references",
            "inbox_id",
            "inbox_sha256",
        }
        and value
    }
    result = ws.commit(
        title=data["title"].strip(),
        description=data.get("description", "").strip(),
        tags=data.get("tags", []),
        content=data["body"].strip(),
        source="web",
        topic_name=data.get("topic_name") or None,
        topic_update_text=data.get("topic_update_text") or None,
        extra=extra,
        client_request_id="web:" + data["request_id"],
        visibility="private",
    )
    return {
        "path": result["qa_file_path"],
        "topic_path": result["topic_file_path"],
        "index_status": result["indexing"]["status"],
        "details": result["details"],
    }


def edit(ws, path, expected, fields, *, confirm_public=False, reason="편집"):
    path = checked_path(path)
    current, etag = read_version(ws.storage, path)
    verify(current, expected)
    metadata, body = split_metadata(current)
    old_title = metadata.get("title")
    if "body" in fields:
        body = fields["body"]
    if old_title and fields.get("title") and fields["title"] != old_title:
        body = re.sub(
            r"\A(\s*)# " + re.escape(str(old_title)) + r"(?=\r?\n|\Z)",
            lambda m: m[1] + "# " + fields["title"],
            body,
            count=1,
        )
    for key in (
        "title",
        "description",
        "tags",
        "aliases",
        "sources",
        "conditions",
        "conclusion",
        "exceptions",
        "counter_evidence",
        "expires_on",
        "reviewed_on",
        "supersedes",
        "references",
        "visibility",
    ):
        if key in fields:
            if fields[key]:
                metadata[key] = fields[key]
            else:
                metadata.pop(key, None)
    if path.startswith("qa/"):
        if fields.get("visibility") == "public":
            raise ValueError("개인 저널은 공유할 수 없습니다. 공유할 문구를 별도 토픽으로 정리해 주세요.")
        metadata["visibility"] = "private"
    if visibility(path, metadata) == "public" and not confirm_public:
        raise ValueError("공유 토픽에 표시될 본문과 근거를 검토해 주세요.")
    metadata["timestamp"] = datetime.now(timezone.utc).isoformat()
    if not body.strip() or not str(metadata.get("title", "")).strip():
        raise ValueError("제목과 본문을 입력해 주세요.")
    source = markdown(metadata, body)
    ws.writer.write(path, source, previous=current, version=etag, reason=reason)
    ws.queue.enqueue([path])
    return {"path": path, "content_hash": content_hash(source), "index_status": "pending"}


def version(ws, path, version_id):
    record = ws.one(
        """SELECT markdown FROM knowledge_note_versions
                       WHERE owner_id=%s AND file_path=%s AND id=%s""",
        (ws.owner, checked_path(path), version_id),
    )
    if not record:
        raise FileNotFoundError
    return record["markdown"]


def compare(ws, path, version_id):
    old = version(ws, path, version_id)
    live = ws.storage.read_text(path)
    before, after = map(parse_markdown_content, (old, live))
    fields = sorted(set(before["frontmatter"]) | set(after["frontmatter"]))
    changed = [
        {"field": k, "before": before["frontmatter"].get(k), "after": after["frontmatter"].get(k)}
        for k in fields
        if k not in ("timestamp", "record_id") and before["frontmatter"].get(k) != after["frontmatter"].get(k)
    ]
    return {
        "diff": changes(old, live),
        "body_diff": changes(before["body"], after["body"]),
        "metadata_changes": changed,
        "content_hash": content_hash(live),
        "visibility": visibility(path, split_metadata(old)[0]),
        "markdown": old,
    }


def restore(ws, path, expected, version_id, confirm_public):
    old = version(ws, path, version_id)
    current, etag = read_version(ws.storage, path)
    verify(current, expected)
    if visibility(path, split_metadata(old)[0]) == "public" and not confirm_public:
        raise ValueError("이 버전은 공유 토픽입니다. 공유 여부를 확인해 주세요.")
    ws.writer.write(path, old, previous=current, version=etag, reason=f"이력 #{version_id} 복원")
    ws.queue.enqueue([path])
    return {"path": path, "content_hash": content_hash(old)}


def archive(ws, path, expected, archived):
    path = checked_path(path)
    observed = projection_hash(ws.db, ws.owner, path)
    text = ws.storage.read_text(path)
    verify(text, expected)
    with ws.db.transaction() as cur:
        check_projection(cur, ws.owner, path, observed, expected)
        project_document(cur, ws.owner, path, text)
        remember(cur, ws.owner, path, text, "보관" if archived else "보관 해제")
        cur.execute(
            """UPDATE knowledge_library_documents
                       SET archived_at=CASE WHEN %s THEN now() ELSE NULL END
                       WHERE owner_id=%s AND file_path=%s AND content_hash=%s""",
            (archived, ws.owner, path, expected),
        )
    if not archived:
        ws.queue.enqueue([path])
    return {"path": path, "archived": archived}


def reindex(ws, paths):
    paths = list(dict.fromkeys(checked_path(p) for p in paths))
    for path in paths:
        observed = projection_hash(ws.db, ws.owner, path)
        text = ws.storage.read_text(path)
        with ws.db.transaction() as cur:
            check_projection(cur, ws.owner, path, observed, content_hash(text))
            project_document(cur, ws.owner, path, text)
    ws.queue.enqueue(paths)
    return {"queued": paths}


def asset(ws, path, name):
    table = attachments(checked_path(path), ws.storage.read_text(path))
    if name not in table:
        raise FileNotFoundError
    return ws.storage.read_bytes(table[name])
