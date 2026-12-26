"""Immutable baseline read models, local usage and explicit, preview-bound downloads."""

import json
from hashlib import sha256
from io import BytesIO
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from src.baselines.integrity import release_info, verify_snapshot
from src.baselines.search import BaselineSearcher
from src.baselines.service import BaselineRepository, BaselineService
from src.core.storage.versions import WriteConflict, content_hash
from src.library.notes import changes, checked_path
from src.wiki.domain.parser import parse_markdown_content, split_metadata


def service(ws):
    return BaselineService(ws.owner, ws.storage, BaselineRepository(ws.db))


def listing(ws, query=""):
    drafts = ws.rows(
        """
        SELECT draft_id,name,version,purpose,base_release_id,status,created_at,
               cardinality(source_paths) AS documents
        FROM knowledge_baseline_drafts WHERE owner_id=%s AND status<>'confirmed'
        ORDER BY created_at DESC
    """,
        (ws.owner,),
    )
    releases = ws.rows(
        """
        SELECT r.release_id,r.name,r.version,r.purpose,r.base_release_id,r.manifest_hash,
               r.status,r.confirmed_at,count(b.file_path) AS documents,
               count(b.file_path) FILTER (WHERE b.content_hash IS DISTINCT FROM c.content_hash
                                        OR c.archived_at IS NOT NULL) AS changed
        FROM knowledge_baseline_releases r
        LEFT JOIN knowledge_baseline_documents b ON r.release_id=b.release_id AND r.owner_id=b.owner_id AND b.chunk_index=0
        LEFT JOIN knowledge_library_catalog c ON c.owner_id=b.owner_id AND c.file_path=b.file_path
        WHERE r.owner_id=%s GROUP BY r.release_id ORDER BY r.confirmed_at DESC
    """,
        (ws.owner,),
    )

    def matches(row):
        return all(
            word in " ".join(row[k] for k in ("name", "purpose", "version")).lower()
            for word in query.lower().split()
        )

    return {
        "configured": ws.configured,
        "drafts": list(filter(matches, drafts)),
        "releases": list(filter(matches, releases)),
    }


def _draft(ws, draft_id):
    item = ws.one(
        """SELECT draft_id,name,version,purpose,status,base_release_id,source_hashes,
                     source_paths,reviewed_sources,directory_path,created_at FROM knowledge_baseline_drafts
                     WHERE owner_id=%s AND draft_id=%s AND status='pending'""",
        (ws.owner, draft_id),
    )
    if not item:
        raise FileNotFoundError
    return item


def prepare(ws, name, version, purpose, paths, base_release_id=None, replacing=None):
    if replacing:
        original = _draft(ws, replacing)
        name, version, base_release_id = original["name"], original["version"], original["base_release_id"]
    return service(ws).prepare(
        name=name,
        version=version,
        purpose=purpose,
        source_paths=[checked_path(p) for p in paths],
        base_release_id=str(base_release_id) if base_release_id else None,
        replacing=replacing,
    )


def _read(storage, path):
    try:
        return storage.read_text(path)
    except FileNotFoundError:
        return None


def _live(ws, path, source, digest):
    current = _read(ws.storage, checked_path(path))
    live_hash = content_hash(current) if current is not None else None
    row = ws.one(
        """SELECT c.archived_at,d.content_hash AS indexed_hash FROM knowledge_library_catalog c
                     LEFT JOIN knowledge_documents d ON d.owner_id=c.owner_id AND d.file_path=c.file_path
                         AND d.chunk_index=0 WHERE c.owner_id=%s AND c.file_path=%s""",
        (ws.owner, path),
    )
    archived = bool(row and row["archived_at"])
    indexed = bool(row and current is not None and row["indexed_hash"] == live_hash and not archived)
    meta = parse_markdown_content(source or "")["frontmatter"]
    return {
        "path": path,
        "title": meta.get("title") or path,
        "expected": digest,
        "current": live_hash,
        "indexed": indexed,
        "archived": archived,
        "markdown": source,
        "visibility": "public"
        if path.startswith("topics/") and meta.get("visibility") == "public"
        else "private",
        "diff": changes(source, current, "검토한 내용", "현재 원문")
        if source is not None and current is not None
        else [],
        "tests": meta.get("references") or [],
    }


def draft_detail(ws, draft_id):
    draft = _draft(ws, draft_id)
    snapshots = draft.pop("reviewed_sources") or {}
    documents = []
    for path in draft.pop("source_paths"):
        digest = draft["source_hashes"][path]
        text = snapshots.get(path)
        if text is None:
            current = _read(ws.storage, path)
            if current is not None and content_hash(current) == digest:
                text = current
        documents.append(_live(ws, path, text, digest))
    draft["documents"] = documents
    draft["ready"] = bool(documents) and all(
        d["current"] == d["expected"]
        and d["indexed"]
        and d["markdown"] is not None
        and content_hash(d["markdown"]) == d["expected"]
        for d in documents
    )
    if draft["base_release_id"]:
        draft["comparison"] = compare_parent(ws, draft["base_release_id"], documents)
    return draft


def reject(ws, draft_id):
    if not ws.execute(
        """UPDATE knowledge_baseline_drafts SET status='rejected'
                         WHERE owner_id=%s AND draft_id=%s AND status='pending'""",
        (ws.owner, draft_id),
    ):
        raise WriteConflict("이미 처리된 초안입니다.")
    return {"status": "rejected"}


def _release(ws, release_id):
    return release_info(ws.db, ws.owner, release_id)


def inspect(ws, row):
    return verify_snapshot(ws.db, ws.owner, ws.storage, row)


def compare_parent(ws, parent_id, documents):
    parent = _release(ws, parent_id)
    history = _uses(ws, parent_id)
    try:
        _, previous = inspect(ws, parent)
    except WriteConflict as exc:
        return {"error": str(exc), "uses": history}
    next_set = {d["path"]: d["markdown"] or "" for d in documents}
    return {
        "name": parent["name"],
        "version": parent["version"],
        "uses": history,
        "files": [
            {
                "path": path,
                "diff": changes(previous.get(path, ""), next_set.get(path, ""), "이전 기준본", "이번 버전"),
            }
            for path in sorted(previous.keys() | next_set.keys())
            if previous.get(path) != next_set.get(path)
        ],
    }


def _uses(ws, release_id):
    return ws.rows(
        """SELECT project,task,tests,recorded_at FROM knowledge_baseline_uses
                      WHERE owner_id=%s AND release_id=%s ORDER BY recorded_at DESC""",
        (ws.owner, release_id),
    )


def detail(ws, release_id):
    item = _release(ws, release_id)
    item["uses"] = _uses(ws, release_id)
    item["exports"] = ws.rows(
        """SELECT destination,document_paths,digest,created_at FROM knowledge_baseline_exports
                                  WHERE owner_id=%s AND release_id=%s ORDER BY created_at DESC""",
        (ws.owner, release_id),
    )
    try:
        _, snapshots = inspect(ws, item)
    except WriteConflict as exc:
        return {**item, "verified": False, "error": str(exc), "documents": []}
    docs = [_live(ws, p, v, content_hash(v)) for p, v in snapshots.items()]
    if item["base_release_id"]:
        item["comparison"] = compare_parent(ws, item["base_release_id"], docs)
    return {**item, "verified": True, "documents": docs}


def change_status(ws, release_id, status):
    column = {"retired": "retired_at", "revoked": "revoked_at"}[status]
    if not ws.execute(
        f"""UPDATE knowledge_baseline_releases SET status=%s,{column}=now()
                           WHERE owner_id=%s AND release_id=%s AND (status='confirmed'
                           OR (status='retired' AND %s='revoked'))""",
        (status, ws.owner, release_id, status),
    ):
        raise WriteConflict("사용할 수 없거나 이미 변경된 기준본입니다.")
    return {"status": status}


def use(ws, release_id, project, task, tests):
    row = _release(ws, release_id)
    inspect(ws, row)
    if not ws.execute(
        """INSERT INTO knowledge_baseline_uses(id,owner_id,release_id,project,task,tests)
                         SELECT %s,owner_id,release_id,%s,%s,%s FROM knowledge_baseline_releases
                         WHERE owner_id=%s AND release_id=%s AND status='confirmed' FOR SHARE""",
        (uuid4(), project, task, tests, ws.owner, release_id),
    ):
        raise WriteConflict("사용 중인 확정본만 기록할 수 있습니다.")
    return {"recorded": True}


def search(ws, release_id, query):
    item = _release(ws, release_id)
    if item["status"] != "confirmed":
        raise WriteConflict("선택한 기준본은 사용이 종료되었습니다.")
    inspect(ws, item)
    try:
        provider = ws.embeddings
    except Exception:
        provider = None
    searcher = BaselineSearcher(ws.db, provider, ws.owner)
    matches = searcher.search(query, release_id, 10)
    response = {"status": "matched" if matches else "no_evidence", "matches": matches}
    if searcher.keyword_only:
        response["warning"] = "의미 검색을 사용할 수 없어 이 기준본의 단어 일치 결과만 표시합니다."
    return response


def zip_bytes(files):
    # Deterministic archives permit exact re-download and digest comparison.
    out = BytesIO()
    with ZipFile(out, "w", compression=ZIP_DEFLATED) as archive:
        for name, value in sorted(files.items()):
            archive.writestr(ZipInfo(name), value, compress_type=ZIP_DEFLATED)
    return out.getvalue()


def package(ws, release_id, *, destination, mode, passages):
    row = _release(ws, release_id)
    if row["status"] == "revoked" or (mode == "share" and row["status"] != "confirmed"):
        raise WriteConflict("이 상태에서는 지정한 방식으로 내보낼 수 없습니다.")
    manifest, sources = inspect(ws, row)
    if mode == "original":
        if passages:
            raise ValueError("개인 보관용 원본에는 전체 확정 문서가 포함됩니다.")
        root = row["directory_path"]
        files = {
            root + "/baseline.yaml": manifest,
            **{root + "/documents/" + p: v for p, v in sources.items()},
        }
        paths = list(sources)
    else:
        if not passages:
            raise ValueError("공유할 본문 구절을 선택하세요.")
        files, paths, entries = {}, [], []
        for i, portion in enumerate(passages, 1):
            path, selected = portion["path"], portion["text"].strip()
            if path not in sources or not selected or selected not in split_metadata(sources[path])[1]:
                raise ValueError("선택한 문서 본문에 있는 연속된 구절만 내보낼 수 있습니다.")
            name = f"passages/{i:03}.md"
            files[name] = selected + "\n"
            entries.append(
                {
                    "file": name,
                    "sha256": content_hash(files[name]),
                    "source_sha256": content_hash(sources[path]),
                }
            )
            paths.append(path)
        files["selection.json"] = json.dumps(
            {
                "kind": "KnowledgeBaselineSelection",
                "version": row["version"],
                "release": str(release_id),
                "manifest_sha256": row["manifest_hash"],
                "passages": entries,
            },
            indent=2,
            ensure_ascii=False,
        )
    zipped = zip_bytes(files)
    digest = sha256(zipped).hexdigest()
    proof = content_hash(json.dumps([str(release_id), destination, mode, paths, digest], ensure_ascii=False))
    return {"files": files, "destination": destination, "sha256": digest, "proof": proof}, zipped, paths


def export(ws, release_id, proof, **selection):
    preview, zipped, paths = package(ws, release_id, **selection)
    if preview["proof"] != proof:
        raise WriteConflict("미리 본 대상·구절과 내보내기가 다릅니다. 다시 확인하세요.")
    if not ws.execute(
        """
        INSERT INTO knowledge_baseline_exports(id,owner_id,release_id,destination,document_paths,digest)
        SELECT %s,owner_id,release_id,%s,%s,%s FROM knowledge_baseline_releases
        WHERE owner_id=%s AND release_id=%s AND (status='confirmed' OR (status='retired' AND %s='original'))
        FOR SHARE
    """,
        (
            uuid4(),
            selection["destination"],
            paths,
            preview["sha256"],
            ws.owner,
            release_id,
            selection["mode"],
        ),
    ):
        raise WriteConflict("기준본 사용 상태가 변경됐습니다.")
    return zipped
