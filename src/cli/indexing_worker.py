"""Single-consumer worker for the durable indexing queue."""

import signal
import sys
from pathlib import Path
from threading import Event
from time import monotonic

BATCH_SIZE = 100
POLL_SECONDS = 20
READY = Path("/tmp/knowledge-worker-ready")


def serve(handler, stop: Event, ready: Path = READY) -> int:
    database = handler.database_factory()
    failures = 0
    next_report = 0
    try:
        repository = handler.repository_factory(database)
        while not stop.is_set():
            try:
                # The repository checks the schema once. Each claim releases its
                # pooled connection before any external calls or idle wait.
                result = handler.process_batch(repository, limit=BATCH_SIZE, force=False)
            except Exception as exc:
                failures += 1
                print(f"indexing poll failed type={type(exc).__name__} failures={failures}",
                      file=sys.stderr, flush=True)
                if failures >= 3:
                    return 1
                stop.wait(POLL_SECONDS * failures)
                continue

            now = monotonic()
            if not next_report:
                ready.touch()
            if failures or result["status"] != "empty" or now >= next_report:
                print(f"indexing status={result['status']} claimed={result.get('claimed', 0)} "
                      f"processed={result['processed']}", flush=True)
                next_report = now + 900
            failures = 0
            if result.get("claimed", 0) < BATCH_SIZE:
                stop.wait(POLL_SECONDS)
        return 0
    finally:
        database.close()


def main() -> int:
    from src.api.agent_tool import create_indexing_retry_handler

    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    return serve(create_indexing_retry_handler(), stop)


if __name__ == "__main__":
    sys.exit(main())
