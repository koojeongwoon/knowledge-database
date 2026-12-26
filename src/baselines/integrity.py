"""The web and MCP clients use one release and snapshot verification policy."""

from collections import defaultdict

import yaml

from src.baselines.service import expected_chunks, normalize_live_source_path
from src.core.storage.versions import WriteConflict, content_hash


def _rows(db, sql, params):
    with db.cursor() as cur:
        cur.execute(sql, params)
        columns = [field[0] for field in cur.description]
        for row in cur:
            yield dict(zip(columns, row))


def _read(storage, path):
    try:
        return storage.read_text(path)
    except FileNotFoundError:
        return None


def release_info(db, owner, release_id):
    row = next(
        _rows(
            db,
            """
        SELECT release_id,name,version,purpose,base_release_id,manifest_hash,directory_path,
               status,confirmed_at,retired_at,revoked_at
        FROM knowledge_baseline_releases WHERE owner_id=%s AND release_id=%s
    """,
            (owner, release_id),
        ),
        None,
    )
    if not row:
        raise FileNotFoundError
    return row


def verify_snapshot(db, owner, storage, row):
    """Return only hash-matched snapshot bytes. Never fall back to current files."""
    release_id = row["release_id"]
    root = row["directory_path"]
    if root != f"baselines/{row['name']}/{row['version']}" or ".." in root.split("/"):
        raise ValueError("확정본 경로가 이름·버전과 일치하지 않습니다.")
    manifest = _read(storage, root + "/baseline.yaml")
    if not manifest or content_hash(manifest) != row["manifest_hash"]:
        raise WriteConflict("기준본 목록이 없거나 해시가 다릅니다. 사용과 내보내기를 중단했습니다.")
    info = yaml.safe_load(manifest)
    if (
        info.get("release_id") != str(release_id)
        or info.get("name") != row["name"]
        or info.get("version") != row["version"]
        or info.get("purpose") != row["purpose"]
        or str(info.get("base_release_id")) != str(row["base_release_id"])
    ):
        raise WriteConflict("목록과 기준본 정보가 다릅니다.")
    chunks = defaultdict(list)
    for item in _rows(
        db,
        """
        SELECT file_path,chunk_index,content,parent_content,snapshot_path,content_hash
        FROM knowledge_baseline_documents WHERE owner_id=%s AND release_id=%s
        ORDER BY file_path,chunk_index
    """,
        (owner, release_id),
    ):
        chunks[item["file_path"]].append(
            (
                item["chunk_index"],
                item["content"],
                item["parent_content"],
                item["snapshot_path"],
                item["content_hash"],
            )
        )
    snapshots = {}
    for doc in info["documents"]:
        path = normalize_live_source_path(doc["source_path"])
        if path != doc["source_path"]:
            raise WriteConflict("확정본의 원문 경로를 확인할 수 없습니다.")
        dest = f"{root}/documents/{path}"
        if dest != doc["snapshot_path"] or path in snapshots:
            raise WriteConflict("확정 경로나 문서 목록이 다릅니다.")
        text = _read(storage, dest)
        if text is None or content_hash(text) != doc["sha256"]:
            raise WriteConflict(f"확정 문서가 없거나 해시가 다릅니다. {path}")
        expected = [(i, *pair, dest, doc["sha256"]) for i, pair in enumerate(expected_chunks(text))]
        if not expected or chunks.get(path) != expected:
            raise WriteConflict(f"확정 문서와 검색 색인이 일치하지 않습니다. {path}")
        snapshots[path] = text
    if not snapshots or snapshots.keys() != chunks.keys():
        raise WriteConflict("확정 문서와 색인 목록이 다릅니다.")
    return manifest, snapshots
