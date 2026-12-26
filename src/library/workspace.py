"""Request scoped services. The owner comes exclusively from the authentication layer."""

from datetime import datetime, timezone
from functools import cached_property

from src.core.config import current_user_config
from src.core.database.factory import DatabaseManager
from src.core.storage.factory import StorageManager
from src.indexing.composition import create_embedding_service
from src.indexing.domain.embedding import FakeEmbeddingService
from src.indexing.infrastructure.job_repository import IndexingJobRepository
from src.indexing.infrastructure.repository import IndexingRepository
from src.settings.inbox import InboxService
from src.settings.service import UserSettingsService
from src.wiki.application.integration import (
    KnowledgeCommitCoordinator,
    WikiIntegrationManager,
)
from src.wiki.library_repository import LibraryWriter, check_owner


class StorageSetupRequired(ConnectionError):
    """A new account has no usable object storage configuration yet."""


def runtime(owner):
    settings = UserSettingsService()
    try:
        config = settings.get_storage_runtime_config(owner)
    finally:
        settings.db_manager.close()
    return Workspace(owner, DatabaseManager(), config)


class Workspace:
    def __init__(self, owner, db, config, *, storage=None, embeddings=None):
        self.owner = check_owner(owner)
        self.config = {**config, "user_id": self.owner}
        self.db = db
        self.queue = IndexingJobRepository(db)
        self._storage = storage
        self._embeddings = embeddings

    @property
    def configured(self):
        config = self.config.get("storage") or {}
        return self._storage is not None or all(
            config.get(key)
            for key in (
                "s3_endpoint_url",
                "s3_bucket_name",
                "s3_access_key_id",
                "s3_secret_access_key",
            )
        )

    @cached_property
    def storage(self):
        if self._storage is not None:
            return self._storage
        if not self.configured:
            raise StorageSetupRequired("설정에서 S3/R2 저장소를 먼저 연결해 주세요.")
        if (current_user_config.get() or {}).get("user_id") != self.owner:
            raise PermissionError
        return StorageManager(user_id=self.owner)

    @cached_property
    def embeddings(self):
        if self._embeddings is not None:
            return self._embeddings
        provider = create_embedding_service()
        if isinstance(provider, FakeEmbeddingService):
            raise RuntimeError("테스트용 임베딩은 의미 검색에 사용할 수 없습니다.")
        return provider

    @cached_property
    def inbox(self):
        return InboxService(self.owner, self.storage)

    @cached_property
    def writer(self):
        return LibraryWriter(self.owner, self.db, self.storage)

    @cached_property
    def coordinator(self):
        manager = WikiIntegrationManager(
            self.storage,
            IndexingRepository(self.db),
            lambda: datetime.now(timezone.utc),
            self.writer,
        )
        return KnowledgeCommitCoordinator(manager, self.queue)

    def commit(self, **kwargs):
        return self.coordinator.commit(**kwargs)

    def rows(self, sql, args=()):
        with self.db.cursor() as cur:
            cur.execute(sql, args)
            names = [column[0] for column in cur.description]
            return [dict(zip(names, values)) for values in cur.fetchall()]

    def one(self, sql, args=()):
        results = self.rows(sql, args)
        return results[0] if results else None

    def execute(self, sql, args):
        with self.db.transaction() as cur:
            cur.execute(sql, args)
            return cur.rowcount
