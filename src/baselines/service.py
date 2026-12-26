import hashlib
import json
import posixpath
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import yaml

from src.core.storage.versions import write_version
from src.wiki.domain.parser import chunk_text, parse_markdown_content, split_markdown_by_headers


LIVE_ROOTS = ("qa/", "topics/")
BASELINE_DRAFT_ROOT = "baseline-drafts"
BASELINE_ROOT = "baselines"


def _safe_segment(value: str, field: str) -> str:
    normalized = re.sub(r"[^0-9A-Za-z가-힣._-]+", "-", value.strip()).strip("-.")
    if not normalized or normalized in {".", ".."}:
        raise ValueError(f"{field} 값이 올바르지 않습니다.")
    limit = 80 if field == "version" else 160
    if len(normalized) > limit:
        raise ValueError(f"{field} 값은 {limit}자 이내여야 합니다.")
    return normalized


def normalize_live_source_path(path: str) -> str:
    normalized = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    if normalized.startswith("../") or not normalized.endswith(".md"):
        raise ValueError("기준본 원본은 qa/ 또는 topics/ 아래의 Markdown이어야 합니다.")
    if not normalized.startswith(LIVE_ROOTS):
        raise ValueError("기준본 원본은 qa/ 또는 topics/의 일반 지식만 사용할 수 있습니다.")
    return normalized


def is_baseline_path(path: str) -> bool:
    normalized = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    return (
        normalized == BASELINE_ROOT
        or normalized.startswith(BASELINE_ROOT + "/")
        or (normalized == BASELINE_DRAFT_ROOT or normalized.startswith(BASELINE_DRAFT_ROOT + "/"))
    )


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _find_value_error(error: Exception) -> ValueError | None:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, ValueError):
            return current
        current = current.__cause__ or current.__context__
    return None


@dataclass(frozen=True)
class BaselineDraft:
    draft_id: str
    name: str
    version: str
    purpose: str
    source_paths: tuple[str, ...]
    source_hashes: dict[str, str]
    directory_path: str
    base_release_id: str | None
    reviewed_sources: dict | None = field(default=None, repr=False)


def expected_chunks(source):
    body = parse_markdown_content(source)["body"]
    return [
        (content, section["content"])
        for section in split_markdown_by_headers(body)
        for content in chunk_text(section["content"])
    ]


class BaselineRepository:
    def __init__(self, db_manager):
        self.db_manager = db_manager

    def is_persisted(self, owner_id, identifier, *, release):
        # If COMMIT succeeded but the connection broke, never undo the objects.
        table, key = (
            ("knowledge_baseline_releases", "release_id")
            if release
            else ("knowledge_baseline_drafts", "draft_id")
        )
        with self.db_manager.cursor() as cur:
            cur.execute(f"SELECT 1 FROM {table} WHERE owner_id=%s AND {key}=%s", (owner_id, identifier))
            return bool(cur.fetchone())

    def create_draft(self, owner_id: str, draft: BaselineDraft, *, replacing=None) -> None:
        with self.db_manager.transaction() as cur:
            if replacing:
                cur.execute(
                    """
                    UPDATE knowledge_baseline_drafts SET status='rejected'
                    WHERE owner_id=%s AND draft_id=%s AND status='pending'
                      AND name=%s AND version=%s
                """,
                    (owner_id, replacing, draft.name, draft.version),
                )
                if cur.rowcount != 1:
                    raise ValueError("이미 처리되었거나 존재하지 않는 기준본 초안입니다.")
            if draft.base_release_id:
                cur.execute(
                    """SELECT 1 FROM knowledge_baseline_releases WHERE owner_id=%s
                                AND release_id=%s AND status='confirmed'""",
                    (owner_id, draft.base_release_id),
                )
                if not cur.fetchone():
                    raise ValueError("참조할 기준본이 없습니다.")
            cur.execute(
                """SELECT 1 FROM knowledge_library_documents WHERE owner_id=%s
                            AND file_path=ANY(%s) AND archived_at IS NOT NULL""",
                (owner_id, list(draft.source_paths)),
            )
            if cur.fetchone():
                raise ValueError("보관된 문서는 원본으로 선택할 수 없습니다.")
            cur.execute(
                """
                INSERT INTO knowledge_baseline_drafts (
                    draft_id, owner_id, name, version, purpose, base_release_id,
                    source_paths, source_hashes, directory_path, reviewed_sources
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb) ON CONFLICT DO NOTHING
            """,
                (
                    draft.draft_id,
                    owner_id,
                    draft.name,
                    draft.version,
                    draft.purpose,
                    draft.base_release_id,
                    list(draft.source_paths),
                    json.dumps(draft.source_hashes, ensure_ascii=False),
                    draft.directory_path,
                    json.dumps(draft.reviewed_sources, ensure_ascii=False),
                ),
            )
            if cur.rowcount != 1:
                raise ValueError(
                    "사용 중인 이름과 버전입니다. 기존 초안을 갱신하거나 다른 버전을 입력하세요."
                )

    def get_pending_draft(self, owner_id: str, draft_id: str) -> BaselineDraft | None:
        with self.db_manager.cursor() as cur:
            cur.execute(
                """
                SELECT draft_id, name, version, purpose, source_paths, source_hashes,
                       directory_path, base_release_id
                FROM knowledge_baseline_drafts
                WHERE owner_id = %s AND draft_id = %s AND status = 'pending'
            """,
                (owner_id, draft_id),
            )
            row = cur.fetchone()
        if not row:
            return None
        hashes = row[5] if isinstance(row[5], dict) else json.loads(row[5])
        return BaselineDraft(
            draft_id=str(row[0]),
            name=row[1],
            version=row[2],
            purpose=row[3],
            source_paths=tuple(row[4]),
            source_hashes=hashes,
            directory_path=row[6],
            base_release_id=str(row[7]) if row[7] else None,
        )

    def confirm(
        self,
        owner_id: str,
        draft: BaselineDraft,
        release_id: str,
        release_dir: str,
        manifest_hash: str,
        materialize: Callable[[], None],
    ) -> None:
        with self.db_manager.transaction() as cur:
            lock_key = f"knowledge-baseline:{owner_id}:{draft.name}:{draft.version}"
            cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))
            cur.execute(
                """
                SELECT 1 FROM knowledge_baseline_drafts
                WHERE owner_id = %s AND draft_id = %s AND status = 'pending'
                FOR UPDATE
            """,
                (owner_id, draft.draft_id),
            )
            if not cur.fetchone():
                raise ValueError("이미 처리되었거나 존재하지 않는 기준본 초안입니다.")
            if draft.base_release_id:
                cur.execute(
                    """
                    SELECT 1 FROM knowledge_baseline_releases
                    WHERE owner_id = %s AND release_id = %s AND status = 'confirmed'
                """,
                    (owner_id, draft.base_release_id),
                )
                if not cur.fetchone():
                    raise ValueError("기준이 되는 확정본을 찾을 수 없습니다.")
            for source_path, expected_hash in draft.source_hashes.items():
                cur.execute(
                    """
                    SELECT chunk_index,content,parent_content FROM knowledge_live_documents
                    WHERE owner_id = %s AND file_path = %s AND content_hash = %s
                    ORDER BY chunk_index FOR SHARE OF knowledge_live_documents
                """,
                    (owner_id, source_path, expected_hash),
                )
                chunks = cur.fetchall()
                if (
                    not chunks
                    or not draft.reviewed_sources
                    or chunks
                    != [
                        (i, *value)
                        for i, value in enumerate(expected_chunks(draft.reviewed_sources[source_path]))
                    ]
                ):
                    raise ValueError(
                        f"최신 원본과 일치하는 인덱스가 없습니다. 먼저 해당 문서를 인덱싱하세요: {source_path}"
                    )

            materialize()
            cur.execute(
                """
                INSERT INTO knowledge_baseline_releases (
                    release_id, owner_id, name, version, purpose, base_release_id,
                    directory_path, manifest_hash
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
                (
                    release_id,
                    owner_id,
                    draft.name,
                    draft.version,
                    draft.purpose,
                    draft.base_release_id,
                    release_dir,
                    manifest_hash,
                ),
            )
            for source_path in draft.source_paths:
                snapshot_path = f"{release_dir}/documents/{source_path}"
                cur.execute(
                    """
                    INSERT INTO knowledge_baseline_documents (
                        release_id, owner_id, file_path, snapshot_path, chunk_index,
                        doc_type, title, description, tags, content, parent_content,
                        raw_frontmatter, content_hash, embedding
                    )
                    SELECT %s, %s, file_path, %s, chunk_index, doc_type, title,
                           description, tags, content, parent_content, raw_frontmatter,
                           content_hash, embedding
                    FROM knowledge_live_documents
                    WHERE owner_id = %s AND file_path = %s AND content_hash = %s
                """,
                    (
                        release_id,
                        owner_id,
                        snapshot_path,
                        owner_id,
                        source_path,
                        draft.source_hashes[source_path],
                    ),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"최신 원본과 일치하는 인덱스가 없습니다: {source_path}")
            cur.execute(
                """
                UPDATE knowledge_baseline_drafts
                SET status = 'confirmed', confirmed_at = CURRENT_TIMESTAMP
                WHERE owner_id = %s AND draft_id = %s AND status = 'pending'
            """,
                (owner_id, draft.draft_id),
            )
            if cur.rowcount != 1:
                raise ValueError("이미 처리되었거나 존재하지 않는 기준본 초안입니다.")


class BaselineService:
    def __init__(self, owner_id: str, storage, repository: BaselineRepository):
        if not owner_id or owner_id == "SYSTEM":
            raise ValueError("기준본은 인증된 사용자만 관리할 수 있습니다.")
        self.owner_id = owner_id
        self.storage = storage
        self.repository = repository

    def prepare(
        self,
        *,
        name: str,
        version: str,
        purpose: str,
        source_paths: list[str],
        base_release_id: str | None = None,
        replacing: str | None = None,
    ) -> dict[str, Any]:
        safe_name = _safe_segment(name, "name")
        safe_version = _safe_segment(version, "version")
        if not purpose.strip():
            raise ValueError("기준본의 사용 목적이 필요합니다.")
        paths = tuple(dict.fromkeys(normalize_live_source_path(path) for path in source_paths))
        if not paths:
            raise ValueError("기준본에 포함할 원본 경로가 필요합니다.")
        if len(paths) > 200 or any(
            len(f"baselines/{safe_name}/{safe_version}/documents/{p}") > 512 for p in paths
        ):
            raise ValueError("기준본의 문서 수 또는 경로가 너무 깁니다.")
        sources = {path: self.storage.read_text(path) for path in paths}
        hashes = {p: _content_hash(text) for p, text in sources.items()}

        draft_id = str(uuid.uuid4())
        directory = f"{BASELINE_DRAFT_ROOT}/{draft_id}"
        draft = BaselineDraft(
            draft_id=draft_id,
            name=safe_name,
            version=safe_version,
            purpose=purpose.strip(),
            source_paths=paths,
            source_hashes=hashes,
            directory_path=directory,
            base_release_id=base_release_id,
            reviewed_sources=sources,
        )
        manifest = {
            "kind": "KnowledgeBaselineDraft",
            "status": "pending",
            "draft_id": draft_id,
            "name": safe_name,
            "version": safe_version,
            "purpose": draft.purpose,
            "base_release_id": base_release_id,
            "sources": [{"path": path, "sha256": hashes[path]} for path in paths],
        }
        manifest_path = f"{directory}/baseline.yaml"
        etag = write_version(
            self.storage, manifest_path, yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False)
        )
        try:
            if replacing:
                self.repository.create_draft(self.owner_id, draft, replacing=replacing)
            else:
                self.repository.create_draft(self.owner_id, draft)
        except Exception as exc:
            self._cleanup([(manifest_path, etag)], exc, draft_id, release=False)
            domain = _find_value_error(exc)
            if domain and domain is not exc:
                raise domain from exc
            raise
        return manifest | {"directory_path": directory}

    def _cleanup(self, created, error, identifier, *, release):
        # Only remove objects for which this attempt won the conditional put.
        if not created:
            return
        if hasattr(type(self.repository), "is_persisted"):
            try:
                if self.repository.is_persisted(self.owner_id, identifier, release=release):
                    return
            except Exception:
                if hasattr(error, "add_note"):
                    error.add_note("DB 저장 여부를 확인할 수 없어 생성 파일을 유지했습니다.")
                return
        for path, etag in reversed(created):
            try:
                if hasattr(type(self.storage), "delete_created"):
                    self.storage.delete_created(path, etag)
                else:
                    self.storage.delete_file(path)
            except Exception as exc:
                if hasattr(error, "add_note"):
                    error.add_note(f"기준본 확정 실패 후 스토리지 정리도 실패했습니다: {type(exc).__name__}")

    def confirm(self, draft_id: str) -> dict[str, Any]:
        draft = self.repository.get_pending_draft(self.owner_id, draft_id)
        if not draft:
            raise ValueError("확정할 수 있는 기준본 초안을 찾지 못했습니다.")
        if set(draft.source_paths) != set(draft.source_hashes):
            raise ValueError("초안 문서 목록이 해시 목록과 일치하지 않습니다.")
        sources = {}
        for path, expected_hash in draft.source_hashes.items():
            sources[path] = self.storage.read_text(path)
            if _content_hash(sources[path]) != expected_hash:
                raise ValueError(f"초안 생성 후 원본이 변경되었습니다. 초안을 다시 만드세요: {path}")

        from dataclasses import replace

        draft = replace(draft, reviewed_sources=sources)
        release_id = str(uuid.uuid4())
        release_dir = f"{BASELINE_ROOT}/{draft.name}/{draft.version}"
        manifest = {
            "kind": "KnowledgeBaseline",
            "status": "confirmed",
            "release_id": release_id,
            "name": draft.name,
            "version": draft.version,
            "purpose": draft.purpose,
            "base_release_id": draft.base_release_id,
            "documents": [
                {
                    "source_path": path,
                    "snapshot_path": f"{release_dir}/documents/{path}",
                    "sha256": draft.source_hashes[path],
                }
                for path in draft.source_paths
            ],
        }
        manifest_text = yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False)
        manifest_hash = _content_hash(manifest_text)
        created = []

        def store_verified(path, text):
            etag = write_version(self.storage, path, text)
            created.append((path, etag))
            if _content_hash(self.storage.read_text(path)) != _content_hash(text):
                raise ValueError(f"기준본 저장 결과가 검토한 내용과 다릅니다: {path}")

        def materialize() -> None:
            if self.storage.exists(f"{release_dir}/baseline.yaml"):
                raise ValueError("같은 이름과 버전의 확정본 디렉터리가 이미 존재합니다.")
            for path in draft.source_paths:
                store_verified(f"{release_dir}/documents/{path}", sources[path])
            store_verified(f"{release_dir}/baseline.yaml", manifest_text)

        try:
            self.repository.confirm(
                self.owner_id,
                draft,
                release_id,
                release_dir,
                manifest_hash,
                materialize,
            )
        except Exception as error:
            self._cleanup(created, error, release_id, release=True)
            domain_error = _find_value_error(error)
            if domain_error is not None and domain_error is not error:
                raise domain_error from error
            raise
        return manifest | {"directory_path": release_dir, "manifest_sha256": manifest_hash}
