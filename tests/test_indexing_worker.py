from contextvars import ContextVar
from threading import Event
from unittest.mock import MagicMock, Mock, call, patch

from src.api.agent_tool import create_indexing_retry_handler
from src.api.handlers.indexing import IndexingRetryApiHandler
from src.cli.indexing_worker import serve, POLL_SECONDS
from src.indexing.infrastructure.job_repository import IndexingJobRepository


def test_empty_polls_reuse_repository_and_do_not_repeat_migrations(tmp_path, capsys):
    stop = Event()
    ready = tmp_path / "ready"
    database = MagicMock()
    cursor = database.transaction.return_value.__enter__.return_value
    cursor.fetchall.return_value = []
    handler = IndexingRetryApiHandler(lambda: database, IndexingJobRepository, Mock(), Mock(), None)
    with patch("src.core.database.migrations.run_database_migrations") as migrate, \
            patch.object(stop, "wait", side_effect=[False, False, False]) as wait, \
            patch.object(stop, "is_set", side_effect=[False, False, False, True]):
        assert serve(handler, stop, ready) == 0
    migrate.assert_called_once_with(database)
    assert cursor.fetchall.call_count == 3
    assert wait.call_args_list == [call(POLL_SECONDS)] * 3
    assert ready.exists()
    assert capsys.readouterr().out.count("status=empty") == 1
    handler.run_indexing.assert_not_called()
    database.close.assert_called_once()


def test_full_batch_drains_then_stop_finishes_in_flight_work(tmp_path):
    stop = Event()
    context = ContextVar("user", default=None)
    database, repository, settings = Mock(), Mock(), Mock()
    settings.get_storage_runtime_config.return_value = {}
    jobs = [{"owner_id": "a", "file_path": str(i)} for i in range(100)]
    repository.claim.side_effect = [jobs, [{"owner_id": "b", "file_path": "last"}]]

    def index(file_paths):
        if file_paths == ["last"]:
            assert context.get()["user_id"] == "b"
            stop.set()
        return '{"success": true}'

    handler = IndexingRetryApiHandler(lambda: database, lambda db: repository,
                                      lambda: settings, index, context)
    with patch.object(stop, "wait", wraps=stop.wait) as wait:
        assert serve(handler, stop, tmp_path / "ready") == 0
    assert repository.claim.call_args_list == [call(limit=100, force=False)] * 2
    assert repository.complete.call_count == 2
    repository.complete.assert_called_with(["last"], owner_id="b")
    wait.assert_called_once_with(POLL_SECONDS)
    assert context.get() is None


def test_failed_schema_check_is_retried_then_reused(tmp_path):
    stop = Event()
    database = MagicMock()
    database.transaction.return_value.__enter__.return_value.fetchall.return_value = []
    with patch("src.api.agent_tool.DatabaseManager", return_value=database), \
            patch("src.core.database.migrations.run_database_migrations",
                  side_effect=[RuntimeError(), None]) as migrate, \
            patch.object(stop, "wait"), \
            patch.object(stop, "is_set", side_effect=[False, False, False, True]):
        assert serve(create_indexing_retry_handler(), stop, tmp_path / "ready") == 0
    assert migrate.call_count == 2
    assert (tmp_path / "ready").exists()


def test_persistent_failure_backs_off_and_exits_for_restart(tmp_path, capsys):
    stop, handler = Event(), Mock()
    handler.process_batch.side_effect = RuntimeError("private details")
    with patch.object(stop, "wait") as wait:
        assert serve(handler, stop, tmp_path / "ready") == 1
    assert wait.call_args_list == [call(POLL_SECONDS), call(2 * POLL_SECONDS)]
    assert not (tmp_path / "ready").exists()
    assert "private details" not in capsys.readouterr().err
    handler.database_factory.return_value.close.assert_called_once()
