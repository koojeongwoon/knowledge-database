import datetime
import posixpath
from collections.abc import Callable
from typing import Any

from src.core.storage.versions import WriteConflict, read_version, write_version
from src.wiki.domain.parser import split_metadata
from src.api.exceptions import DatabaseException, StorageOperationException
from src.wiki.domain.commit import (
    KnowledgeCommitCommand,
    KnowledgeCommitResult,
    ResourceSummary,
    build_commit_plan,
    normalize_written_paths,
)
from src.wiki.domain.ports import IndexingQueue, TopicMetadataRepository
from src.wiki.domain.synthesis import (
    build_journal_markdown,
    build_new_topic_markdown,
    build_sidecar_markdown,
    slugify,
    synthesize_topic,
)


class ResourceCopyExecutor:
    IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

    def __init__(self, storage):
        self.storage = storage

    def execute(self, plan) -> tuple[str, tuple[str, ...], str]:
        if not plan.resources:
            return plan.command.content, (), ""
        assets_dir = posixpath.join(plan.qa_bundle_dir, "assets")
        copied_images: list[str] = []
        copied_files: list[str] = []
        written: list[str] = []
        summaries = {summary.file_path: summary for summary in plan.resource_summaries}
        try:
            self.storage.makedirs(assets_dir)
            for source_path in plan.resources:
                if not self.storage.exists(source_path):
                    continue
                filename = posixpath.basename(source_path)
                destination = posixpath.join(assets_dir, filename)
                self.storage.copy_file(source_path, destination)
                if filename.lower().endswith(self.IMAGE_EXTENSIONS):
                    copied_images.append(f"![[assets/{filename}]]")
                else:
                    copied_files.append(f"[[assets/{filename}]]")
                summary = summaries.get(source_path)
                if summary is not None:
                    sidecar = posixpath.join(assets_dir, f"{filename}.md")
                    self.storage.write_text(
                        sidecar, build_sidecar_markdown(filename, summary.to_mapping(), plan.timestamp),
                    )
                    written.append(sidecar)
        except Exception as error:
            raise StorageOperationException(f"첨부 자원 복사 처리 중 오류 발생: {error}") from error

        attachments: list[str] = []
        if copied_images:
            attachments.append("### 첨부 이미지\n" + "\n".join(copied_images))
        if copied_files:
            attachments.append("### 첨부 파일 및 리소스\n" + "\n".join(copied_files))
        content = plan.command.content
        if attachments:
            content += "\n\n" + "\n\n".join(attachments)
        count = len(copied_images) + len(copied_files)
        detail = f" (자원 {count}개 복사 및 사이드카 {len(summaries)}개 작성)" if attachments else ""
        return content, tuple(written), detail


class JournalWriteExecutor:
    def __init__(self, storage, writer=None):
        self.storage, self.writer = storage, writer

    def execute(self, plan, content: str) -> str:
        path = plan.qa_file_path
        try:
            text = build_journal_markdown(
                plan.command.title, plan.command.description, list(plan.command.tags),
                content, plan.timestamp, source=plan.command.source, record_id=plan.command.record_id,
                extra=plan.command.extra,
            )
            previous = self.storage.read_text(path) if self.storage.exists(path) else None
            if previous is not None and previous != text:
                raise WriteConflict("같은 기록이 이미 수정됐습니다.")
            if self.writer:
                self.writer.write(path, text, previous=previous)
            elif not previous:
                write_version(self.storage, path, text)
            return path
        except Exception as error:
            raise StorageOperationException(f"Q&A 저널 파일 쓰기 실패: {error}") from error


class TopicSynthesisExecutor:
    def __init__(self, storage, repository: TopicMetadataRepository, writer=None):
        self.storage, self.repository, self.writer = storage, repository, writer

    def execute(self, plan) -> tuple[str | None, str]:
        topic_name = plan.command.topic_name
        if not topic_name:
            return None, ""
        topic_slug = slugify(topic_name)
        if not topic_slug or len(topic_slug) > 180:
            return None, " · 토픽 이름을 확인해 주세요"
        category = "Development"
        try:
            record = self.repository.get_topic_by_name(topic_slug)
            topic_path = record["file_path"] if record else None
            if record:
                category = record["category"]
            if not topic_path:
                for candidate in self.storage.list_files("topics", "*.md"):
                    if posixpath.basename(candidate) == f"{topic_slug}.md":
                        topic_path = candidate
                        parts = candidate.replace("\\", "/").split("/")
                        if len(parts) >= 3:
                            category = parts[1]
                        break
            if not topic_path:
                topic_path = posixpath.join("topics", category, f"{topic_slug}.md")
            self.storage.makedirs(posixpath.dirname(topic_path))
            self.repository.upsert_topic(topic_slug, category, topic_path)
        except Exception as error:
            raise DatabaseException(f"토픽 메타데이터 DB 동기화 실패: {error}") from error

        if not topic_path.startswith("topics/") or ".." in topic_path.split("/"):
            return None, " · 토픽 경로를 확인해 주세요"
        cmd = plan.command
        for attempt in range(3):
            try:
                previous, version = None, None
                if self.storage.exists(topic_path):
                    previous, version = read_version(self.storage, topic_path)
                    header, _ = split_metadata(previous)
                    if header.get("visibility") == "public" and cmd.visibility != "public":
                        return None, " · 공개 토픽에는 비공개 내용을 추가하지 않았습니다"
                    text = synthesize_topic(previous, cmd.topic_update_text, plan.timestamp, cmd.record_id)
                else:
                    text = build_new_topic_markdown(
                        topic_name, list(cmd.tags), cmd.topic_update_text, plan.timestamp,
                        cmd.visibility, cmd.record_id,
                    )
                if self.writer:
                    self.writer.write(topic_path, text, previous=previous, version=version, reason="토픽 합성")
                elif previous != text:
                    write_version(self.storage, topic_path, text, version)
                return topic_path, f" · 토픽 {topic_name} 저장"
            except WriteConflict:
                if attempt == 2:
                    raise
        raise WriteConflict("토픽의 최신 버전을 확인해 주세요.")


class WikiIntegrationManager:
    def __init__(
        self,
        storage,
        topic_repository: TopicMetadataRepository,
        clock: Callable[[], datetime.datetime],
        writer=None,
    ):
        self.storage = storage
        self.topic_repository = topic_repository
        self.clock = clock
        self.resources = ResourceCopyExecutor(storage)
        self.writer = writer
        self.journal = JournalWriteExecutor(storage, writer)
        self.topics = TopicSynthesisExecutor(storage, topic_repository, writer)

    def commit(self, command: KnowledgeCommitCommand, timestamp=None) -> KnowledgeCommitResult:
        plan = build_commit_plan(command, timestamp or self.clock())
        try:
            self.storage.makedirs(plan.qa_bundle_dir)
        except Exception as error:
            raise StorageOperationException(f"저장소 디렉토리 생성 실패: {error}") from error
        content, sidecars, resource_detail = self.resources.execute(plan)
        journal_path = self.journal.execute(plan, content)
        try:
            topic_path, topic_detail = self.topics.execute(plan)
        except Exception:
            # The journal was durably saved. It must still be indexed independently.
            topic_path, topic_detail = None, " · 토픽 저장 실패. 저널에서 내용을 확인해 주세요"
        written = normalize_written_paths((*sidecars, journal_path, *([topic_path] if topic_path else [])))
        return KnowledgeCommitResult(
            qa_file_path=journal_path,
            topic_file_path=topic_path,
            all_resources=plan.resources,
            written_paths=written,
            details=f"저널 저장 완료{topic_detail}{resource_detail}",
        )

    def commit_knowledge(
        self, title: str, description: str, tags: list[str], content: str,
        topic_name: str = None, topic_update_text: str = None,
        image_paths: list[str] = None, resource_paths: list[str] = None,
        resource_summaries: list[dict[str, Any]] = None,
        visibility: str = "private", source: str = "agent-commit", extra: dict = None,
        record_id=None, timestamp=None,
    ) -> dict[str, Any]:
        summaries = tuple(
            ResourceSummary.from_mapping(item)
            for item in (resource_summaries or []) if item.get("file_path")
        )
        if not title.strip() or len(title) > 300 or not content.strip():
            raise ValueError("제목은 300자 이내로 입력하고 본문을 작성해 주세요.")
        return self.commit(KnowledgeCommitCommand(
            title=title, description=description, tags=tuple(tags or ()), content=content,
            topic_name=topic_name, topic_update_text=topic_update_text,
            image_paths=tuple(image_paths or ()), resource_paths=tuple(resource_paths or ()),
            resource_summaries=summaries, visibility=visibility,
            source=source, extra=extra or {}, **({"record_id": record_id} if record_id else {}),
        ), timestamp).to_dict()


class KnowledgeCommitCoordinator:
    def __init__(self, manager: WikiIntegrationManager, queue: IndexingQueue):
        self.manager = manager
        self.queue = queue

    def commit(self, *, client_request_id=None, **kwargs) -> dict[str, Any]:
        writer = self.manager.writer
        if client_request_id is not None and writer:
            record_id, timestamp, receipt = writer.reserve(client_request_id, kwargs)
            if receipt:
                return receipt | {"idempotent_replay": True}
            kwargs.update(record_id=record_id, timestamp=timestamp)
        result = self.manager.commit_knowledge(**kwargs)
        paths = result["written_paths"]
        indexing = {"status": "skipped", "indexed_files": [], "retry_targets": []}
        if paths:
            try:
                self.queue.enqueue(paths)
            except Exception as error:
                raise DatabaseException(
                    "지식 파일은 저장되었지만 인덱싱 작업 등록에 실패했습니다. "
                    f"저장된 파일: {', '.join(paths)}. 원인: {error}"
                ) from error
            indexing = {
                "status": "queued", "indexed_files": [], "retry_targets": [],
                "queued_files": paths,
            }
        result["indexing"] = indexing
        if client_request_id is not None and writer:
            writer.complete(client_request_id, result)
        return result
