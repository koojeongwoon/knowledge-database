import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from src.api.dto import ToolResponse
from src.indexing.domain.execution import active_claim
from src.api.exceptions import DatabaseException, WikiBaseException


@dataclass(frozen=True)
class IndexingRunApiHandler:
    database_factory: Callable[[], Any]
    embedding_factory: Callable[[], Any]
    indexer_factory: Callable[[Any, Any], Any]
    audit: Callable[..., None]

    def run(self, file_paths: Optional[List[str]], user_id: str) -> Dict[str, Any] | ToolResponse:
        try:
            database = self.database_factory()
            database.connect()
        except Exception as exc:
            self.audit("VECTOR_INDEXING_RUN", "FAILED", user_id=user_id,
                       payload={"error": f"DB 연결 실패: {exc}"})
            raise DatabaseException(f"인덱싱 데이터베이스 연결 실패: {exc}") from exc

        try:
            stats = self.indexer_factory(database, self.embedding_factory()).run_indexing(
                file_paths=file_paths,
            )
            self.audit(
                action="VECTOR_INDEXING_RUN", status="FAILED" if stats.get("failed_paths") else "SUCCESS", user_id=user_id,
                payload={"stats": stats, "file_paths": file_paths},
            )
            if stats.get("failed_paths"):
                return ToolResponse(success=False, code="PARTIAL_INDEXING", data=stats,
                                    message="일부 문서를 색인하지 못했습니다.")
            return stats
        except Exception as exc:
            self.audit("VECTOR_INDEXING_RUN", "FAILED", user_id=user_id,
                       payload={"error": str(exc)})
            raise WikiBaseException(f"인덱싱 수행 중 치명적 에러 발생: {exc}") from exc
        finally:
            database.close()


@dataclass(frozen=True)
class IndexingRetryApiHandler:
    database_factory: Callable[[], Any]
    repository_factory: Callable[[Any], Any]
    settings_factory: Callable[[], Any]
    run_indexing: Callable[..., str]
    config_context: Any

    def retry(self, limit: int, force: bool) -> Dict[str, Any]:
        database = self.database_factory()
        try:
            return self.process_batch(self.repository_factory(database), limit, force)
        finally:
            database.close()

    def process_batch(self, repository, limit: int, force: bool) -> Dict[str, Any]:
        try:
            jobs = repository.claim(limit=limit, force=force)
            if not jobs:
                return {"status": "empty", "processed": 0, "jobs": []}

            grouped = defaultdict(list)
            for job in jobs:
                grouped[(job["owner_id"], job.get("claim_token"))].append(job["file_path"])

            processed, results = 0, []
            for (owner_id, claim), paths in grouped.items():
                # Only the worker that claimed this exact generation can finish it.
                scope = {"owner_id": owner_id}
                if claim:
                    scope["claim_token"] = claim
                try:
                    if not owner_id or owner_id == "SYSTEM":
                        raise ValueError("소유자를 확인할 수 없는 작업입니다.")
                    settings = self.settings_factory()
                    try:
                        config = settings.get_storage_runtime_config(owner_id)
                    finally:
                        settings.db_manager.close()
                    token = self.config_context.set({
                        **config, "api_key": f"background:{owner_id}", "user_id": owner_id,
                    })
                    claim_context = active_claim.set(claim)
                    try:
                        response = json.loads(self.run_indexing(file_paths=paths))
                    finally:
                        active_claim.reset(claim_context)
                        self.config_context.reset(token)
                    stats = response.get("data") or {}
                    failed = set(stats.get("failed_paths", []))
                    if not response.get("success") and not failed:
                        failed = set(paths)
                    error = response.get("message") or "색인 재시도 실패"
                except Exception as exc:
                    failed, error, stats = set(paths), str(exc), {}
                completed = [p for p in paths if p not in failed]
                if failed:
                    repository.fail([p for p in paths if p in failed], error, **scope)
                count = 0
                if completed:
                    saved = repository.complete(completed, **scope)
                    count = saved if claim else len(completed)
                    processed += count
                status = "success" if count == len(paths) else (
                    "superseded" if not failed else "partial_failure" if count else "failed"
                )
                results.append({
                    "owner_id": owner_id, "status": status, "file_paths": paths,
                    "stats": stats, **({"error": error} if failed else {}),
                })
            return {
                "status": "success" if processed == len(jobs) else "partial_failure",
                "processed": processed, "claimed": len(jobs), "results": results,
            }
        except Exception as exc:
            raise WikiBaseException(f"인덱싱 재시도 중 오류 발생: {exc}") from exc
