"""Durable receipts, prior versions, and the current projection of an owner's files."""

import json
import posixpath
from contextlib import contextmanager
from uuid import uuid4

from src.api.exceptions import DatabaseException
from src.core.storage.versions import WriteConflict, content_hash, write_version
from src.wiki.domain.parser import (
    comparable_hash,
    extract_wiki_links,
    parse_markdown_content,
)


def check_owner(owner: str) -> str:
    if not isinstance(owner, str) or not owner.strip() or owner.strip() == "SYSTEM":
        raise ValueError("인증된 소유자가 필요합니다.")
    return owner


def projection_hash(db, owner, path):
    """Observe the projection *before* reading storage or computing embeddings."""
    with db.cursor() as cur:
        cur.execute(
            """SELECT content_hash FROM knowledge_library_documents
                       WHERE owner_id=%s AND file_path=%s""",
            (check_owner(owner), path),
        )
        row = cur.fetchone()
        return row[0] if row else None


def lock_document(cur, owner, path):
    # Also serializes creation when there is no row to SELECT FOR UPDATE.
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (json.dumps([check_owner(owner), path]),)
    )
    cur.execute(
        """SELECT content_hash, archived_at FROM knowledge_library_documents
                   WHERE owner_id=%s AND file_path=%s FOR UPDATE""",
        (owner, path),
    )
    return cur.fetchone() or (None, None)


def check_projection(cur, owner, path, observed, incoming=None):
    current, _ = lock_document(cur, owner, path)
    if current != observed and (incoming is None or current != incoming):
        raise WriteConflict("문서가 변경됐습니다. 최신 상태로 다시 시도해 주세요.")


@contextmanager
def document_transaction(db, owner, path):
    """Keep the storage CAS and projection ordered with respect to other writers."""
    try:
        with db.transaction() as cur:
            current, archived_at = lock_document(cur, owner, path)
            if archived_at:
                raise WriteConflict("보관된 문서를 먼저 복원해 주세요.")
            yield cur, current
    except DatabaseException as exc:
        # PostgresDatabaseManager wraps exceptions raised inside a transaction.
        if isinstance(exc.__cause__, WriteConflict):
            raise exc.__cause__ from None
        raise


def project_document(cur, owner, path, source, *, opened=False):
    """Keep pending writes findable even when embeddings are unavailable."""
    if not path.startswith(("qa/", "topics/")):
        return
    parsed = parse_markdown_content(source, path)
    metadata = parsed["frontmatter"]
    first = parsed["body"].split("\n", 1)[0]
    title = metadata.get("title") or (
        first[2:].strip() if first.startswith("# ") else posixpath.basename(path)[:-3]
    )
    cur.execute(
        """
        INSERT INTO knowledge_library_documents AS d
            (owner_id,file_path,title,metadata,body,content_hash,wiki_links,comparable_hash,opened_at)
        VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s,%s,CASE WHEN %s THEN now() END)
        ON CONFLICT (owner_id,file_path) DO UPDATE SET title=excluded.title,
            metadata=excluded.metadata,body=excluded.body,content_hash=excluded.content_hash,
            wiki_links=excluded.wiki_links, comparable_hash=excluded.comparable_hash,
            opened_at=coalesce(excluded.opened_at,d.opened_at),
            updated_at=CASE WHEN d.content_hash<>excluded.content_hash THEN now() ELSE d.updated_at END
        WHERE d.content_hash<>excluded.content_hash OR excluded.opened_at IS NOT NULL
    """,
        (
            check_owner(owner),
            path,
            str(title),
            json.dumps(metadata, default=str, ensure_ascii=False),
            parsed["body"],
            parsed["content_hash"],
            extract_wiki_links(parsed["body"]),
            comparable_hash(parsed["body"]),
            opened,
        ),
    )


def remember(cur, owner, path, source, reason):
    digest = content_hash(source)
    cur.execute(
        """
        INSERT INTO knowledge_note_versions(owner_id,file_path,content_hash,markdown,reason)
        SELECT %s,%s,%s,%s,%s WHERE (
            SELECT content_hash FROM knowledge_note_versions
            WHERE owner_id=%s AND file_path=%s ORDER BY id DESC LIMIT 1
        ) IS DISTINCT FROM %s
    """,
        (owner, path, digest, source, reason, owner, path, digest),
    )


class LibraryWriter:
    def __init__(self, owner, db, storage):
        self.owner = check_owner(owner)
        self.db, self.storage = db, storage

    def reserve(self, key, payload):
        if not isinstance(key, str) or not 1 <= len(key.strip()) <= 160:
            raise ValueError("저장 요청 ID를 확인해 주세요.")
        fingerprint = content_hash(json.dumps(payload, sort_keys=True, ensure_ascii=False))
        with self.db.cursor() as cur:
            cur.execute(
                """
                INSERT INTO knowledge_write_requests AS r(owner_id,request_key,fingerprint,record_id)
                VALUES (%s,%s,%s,%s) ON CONFLICT (owner_id,request_key)
                DO UPDATE SET request_key=excluded.request_key
                RETURNING r.fingerprint,r.record_id,r.created_at,r.receipt
            """,
                (self.owner, key, fingerprint, uuid4()),
            )
            existing, record, created, receipt = cur.fetchone()
        if existing != fingerprint:
            raise WriteConflict("같은 요청 ID로 다른 내용을 저장할 수 없습니다.")
        return record.hex, created, receipt

    def complete(self, key, result):
        with self.db.cursor() as cur:
            cur.execute(
                """
                UPDATE knowledge_write_requests SET receipt=%s::jsonb
                WHERE owner_id=%s AND request_key=%s AND receipt IS NULL
            """,
                (json.dumps(result), self.owner, key),
            )

    def write(self, path, source, *, previous=None, version=None, reason="새 기록"):
        if previous is not None and previous != source:
            # Commit the old bytes first so a post-PUT outage cannot erase the history.
            with document_transaction(self.db, self.owner, path) as (cur, current):
                if current != content_hash(previous) and self.storage.read_text(path) != previous:
                    raise WriteConflict("변경 전 내용이 더 이상 최신 버전이 아닙니다.")
                remember(cur, self.owner, path, previous, "변경 전")
        with document_transaction(self.db, self.owner, path) as (cur, _):
            if previous != source:
                write_version(self.storage, path, source, version)
            elif self.storage.read_text(path) != source:
                raise WriteConflict("저장 요청을 다시 처리하는 중에 문서가 변경됐습니다.")
            project_document(cur, self.owner, path, source)
            remember(cur, self.owner, path, source, reason)
