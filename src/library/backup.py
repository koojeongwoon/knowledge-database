"""Portable personal archive and non-destructive, missing-file recovery.

Relational history is JSONL for inspection. We never execute uploaded SQL,
extract a ZIP to disk, import credentials or apply arbitrary database rows.
"""

import json
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from src.core.storage.versions import WriteConflict, content_hash, write_version
from src.library.notes import attachments, checked_path
from src.wiki.domain.parser import split_metadata
from src.wiki.library_repository import lock_document, project_document, remember

VERSION = "knowledge-personal-v1"
MAX_ENTRIES = 50000
MAX_SIZE = 1024 * 1024 * 1024
MAX_MEMBER = 64 * 1024 * 1024
TABLES = (
    "library_documents",
    "note_versions",
    "review_decisions",
    "edges",
    "topics",
    "write_requests",
    "learning_sessions",
    "learning_questions",
    "learning_attempts",
    "learning_sources",
    "learning_reviews",
    "learning_review_attempts",
    "learning_knowledge_candidates",
    "search_events",
    "search_feedback",
    "search_result_feedback",
    "search_behavior_events",
    "baseline_drafts",
    "baseline_releases",
    "baseline_documents",
    "baseline_uses",
    "baseline_exports",
)


def _safe(name):
    path = PurePosixPath(name)
    if (
        not name
        or str(path) != name
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in name
        or any(ord(c) < 32 for c in name)
        or ":" in name.split("/")[0]
    ):
        raise ValueError("사용할 수 없는 백업 경로입니다.")
    return name


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")).encode()


def _rows(cur, table, owner):
    # 'table' originates solely from TABLES. Vectors can be re-created.
    cur.execute(
        f"""SELECT to_jsonb(t) - 'embedding' - 'owner_id'
                    FROM knowledge_{table} t WHERE owner_id=%s
                    ORDER BY (to_jsonb(t) - 'embedding' - 'owner_id')::text""",
        (owner,),
    )
    for (record,) in cur:
        yield _json(record) + b"\n"


def _database(ws, archive=None):
    result = {}
    with ws.db.transaction() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for table in TABLES:
            name = f"history/{table}.jsonl"
            digest = sha256()
            count = 0
            dest = archive.open(name, "w") if archive else None
            try:
                for line in _rows(cur, table, ws.owner):
                    if dest:
                        dest.write(line)
                    digest.update(line)
                    count += 1
            finally:
                if dest:
                    dest.close()
            result[name] = {"sha256": digest.hexdigest(), "rows": count}
    return result


def create(ws):
    """All reads use this account's storage. Only registered baselines are included."""
    paths = set()
    for root in ("qa", "topics", "inbox"):
        paths.update(
            p
            for p in ws.storage.list_files(root, "*")
            if p.startswith(root + "/") and (p.lower().endswith(".md") or "/assets/" in p or root == "inbox")
        )
    for row in ws.rows("""SELECT file_path FROM knowledge_library_catalog WHERE owner_id=%s""", (ws.owner,)):
        paths.add(checked_path(row["file_path"]))
    for row in ws.rows(
        """SELECT directory_path FROM knowledge_baseline_drafts WHERE owner_id=%s
                           UNION SELECT directory_path FROM knowledge_baseline_releases WHERE owner_id=%s""",
        (ws.owner, ws.owner),
    ):
        paths.add(row["directory_path"] + "/baseline.yaml")
    for row in ws.rows(
        """SELECT snapshot_path FROM knowledge_baseline_documents
                           WHERE owner_id=%s AND chunk_index=0""",
        (ws.owner,),
    ):
        paths.add(row["snapshot_path"])
    state = {
        "version": VERSION,
        "owner": content_hash(ws.owner),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "missing": [],
        "files": {},
    }
    handle = SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        with ZipFile(handle, "w", compression=ZIP_DEFLATED) as archive:
            required = set()
            for path in sorted(paths):
                name = "objects/" + _safe(path)
                try:
                    raw = ws.storage.read_bytes(path)
                except FileNotFoundError:
                    state["missing"].append(path)
                    continue
                archive.writestr(name, raw)
                state["files"][name] = {"sha256": sha256(raw).hexdigest(), "bytes": len(raw)}
                if path.startswith(("qa/", "topics/")) and path.lower().endswith(".md"):
                    required.update(attachments(path, raw.decode("utf-8", errors="replace")).values())
                if path.startswith("inbox/") and path.endswith("/metadata.json"):
                    try:
                        ref = json.loads(raw).get("storage_path")
                        if ref and ref.startswith("inbox/"):
                            required.add(ref)
                    except (ValueError, AttributeError):
                        state["missing"].append(path + " (metadata)")
            state["missing"].extend(sorted(required - paths))
            state["files"].update(_database(ws, archive))
            archive.writestr("inventory.json", _json(state))
        handle.seek(0)
        return handle
    except Exception:
        handle.close()
        raise


def _verify(ws, archive):
    names = archive.namelist()
    if (
        len(names) != len(set(names))
        or len(names) > MAX_ENTRIES
        or "inventory.json" not in names
        or sum(item.file_size for item in archive.infolist()) > MAX_SIZE
    ):
        raise ValueError("백업 형식·항목 수 또는 검사 용량을 확인해 주세요.")
    if archive.getinfo("inventory.json").file_size > 16 * 1024 * 1024:
        raise ValueError("백업 목록이 너무 큽니다.")
    raw = archive.read("inventory.json")
    state = json.loads(raw)
    if state.get("version") != VERSION or state.get("owner") != content_hash(ws.owner):
        raise ValueError("이 계정에서 만든 개인 백업이 아닙니다.")
    files = state["files"]
    expected_db = {f"history/{name}.jsonl" for name in TABLES}
    if not expected_db.issubset(files) or not isinstance(files, dict):
        raise ValueError("백업의 이력 목록이 완전하지 않습니다.")
    missing = sorted(set(files) - set(names))
    extra = sorted(set(names) - set(files) - {"inventory.json"})
    damaged = []
    for name in set(files).intersection(names):
        _safe(name)
        if not name.startswith("objects/") and name not in expected_db:
            raise ValueError("지원하지 않는 백업 항목입니다.")
        digest = sha256()
        try:
            with archive.open(name) as fp:
                while block := fp.read(1024 * 256):
                    digest.update(block)
        except BadZipFile:
            damaged.append(name)
            continue
        if digest.hexdigest() != files[name]["sha256"]:
            damaged.append(name)
    return {
        "valid": not (damaged or missing or extra),
        "damaged": sorted(damaged),
        "missing": missing,
        "extra": extra,
        "missing_at_export": state.get("missing", []),
        "proof": sha256(raw).hexdigest(),
        "created_at": state["created_at"],
    }, files


def check(ws, archive):
    report, files = _verify(ws, archive)
    if not report["valid"]:
        return report
    records = []
    current = _database(ws)
    for name, item in sorted(files.items()):
        if name in current:
            records.append(
                {
                    "path": name,
                    "status": "same" if current[name]["sha256"] == item["sha256"] else "different",
                    "rows": item["rows"],
                    "kind": "history",
                }
            )
            continue
        path = name.removeprefix("objects/")
        try:
            original = ws.storage.read_bytes(path)
            status = "same" if sha256(original).hexdigest() == item["sha256"] else "different"
        except FileNotFoundError:
            status = "missing"
        record = {"path": path, "kind": "file", "status": status}
        if (
            status == "missing"
            and path.startswith(("qa/", "topics/"))
            and path.endswith(".md")
            and "/assets/" not in path
            and archive.getinfo(name).file_size <= MAX_MEMBER
        ):
            try:
                text = archive.read(name).decode()
                fm, _ = split_metadata(text)
                record["title"] = str(fm.get("title") or path)
                record["public"] = path.startswith("topics/") and fm.get("visibility") == "public"
                record["restorable"] = True
                record["preview"] = text[:600]
                record["assets"] = list(attachments(path, text).values())
            except ValueError:
                record["restorable"] = False
        records.append(record)
    return {**report, "records": records}


def restore(ws, archive, proof, paths, allow_public):
    report, files = _verify(ws, archive)
    if not report["valid"] or report["proof"] != proof:
        raise WriteConflict("검사한 자료와 다릅니다. 동일한 백업을 다시 확인해 주세요.")
    notes, assets = {}, set()
    for path in paths:
        name = "objects/" + checked_path(path)
        if name not in files or "/assets/" in path or archive.getinfo(name).file_size > MAX_MEMBER:
            raise ValueError("검사한 백업에 이 문서가 없습니다.")
        text = archive.read(name).decode()
        meta, _ = split_metadata(text)
        if path.startswith("topics/") and meta.get("visibility") == "public" and not allow_public:
            raise ValueError("공유 토픽을 복구하려면 공개 범위를 확인하세요.")
        if ws.storage.exists(path):
            raise WriteConflict("원본이 이미 존재합니다. 덮어쓰지 않습니다.")
        notes[path] = text
        for asset in attachments(path, text).values():
            entry = "objects/" + _safe(asset)
            if entry not in files or archive.getinfo(entry).file_size > MAX_MEMBER:
                raise ValueError("문서가 참조하는 첨부 파일이 누락되었거나 검사 한도를 넘었습니다.")
            if ws.storage.exists(asset):
                if sha256(ws.storage.read_bytes(asset)).hexdigest() != files[entry]["sha256"]:
                    raise WriteConflict("기존 첨부의 내용이 다릅니다. 덮어쓰지 않습니다.")
            else:
                assets.add(asset)
    for path in sorted(assets):
        raw = archive.read("objects/" + path)
        if hasattr(type(ws.storage), "create_bytes"):
            ws.storage.create_bytes(path, raw)
        elif not ws.storage.exists(path):
            ws.storage.write_bytes(path, raw)
        else:
            raise WriteConflict("첨부가 이미 존재합니다.")
    for path, text in notes.items():
        with ws.db.transaction() as cur:
            lock_document(cur, ws.owner, path)
            write_version(ws.storage, path, text)
            if content_hash(ws.storage.read_text(path)) != content_hash(text):
                raise WriteConflict("복구한 원문과 백업 해시가 다릅니다.")
            project_document(cur, ws.owner, path, text)
            remember(cur, ws.owner, path, text, "개인 백업 복구")
        ws.queue.enqueue([path])
    return {"restored": list(notes), "assets": sorted(assets)}


def uploaded(ws, upload, **options):
    try:
        with ZipFile(upload.file) as archive:
            return restore(ws, archive, **options) if options else check(ws, archive)
    except (BadZipFile, TypeError, AttributeError, KeyError, RuntimeError, NotImplementedError) as exc:
        raise ValueError("읽을 수 있는 개인 백업 ZIP을 선택해 주세요.") from exc
