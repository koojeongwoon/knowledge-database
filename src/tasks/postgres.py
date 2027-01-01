"""Durable admission and transitions. Only the current claim can publish a result."""
from collections.abc import Callable
from typing import Literal
from uuid import UUID, uuid4

from src.api_keys.auth import KNOWLEDGE_CLIENT_ID, KNOWLEDGE_TENANT_ID, is_service_access_enforcement_enabled
from src.tasks.domain import Claim, Decision, Identity, Limits, Phase, Task

_FIELDS = """id, owner_id, tool, phase, created_at, updated_at, expires_at, input_key,
             CASE WHEN phase IN ('input_required', 'completed') THEN sealed END"""
_CLEAR_INPUT = "input_key=NULL, review_until=NULL, updated_at=clock_timestamp()"
_ACTIVE = "('queued','running','input_required')"


def _task(row) -> Task:
    key, owner, tool, phase, created, updated, expires, input_key, sealed = row
    return Task(Identity(owner, key, tool), Phase(phase), created, updated, expires, input_key, sealed)


class PostgresTasks:
    def __init__(self, database: Callable, limits: Limits = Limits()):
        self.database = database
        self.limits = limits

    @staticmethod
    def _actor(cur, owner: str):
        # Check the local IAM projection again immediately before execution.
        # A disabled/recreated identity cannot inherit a queued operation.
        enforced = is_service_access_enforcement_enabled()
        cur.execute("""
            SELECT u.user_version, CASE WHEN %s THEN s.access_version END
            FROM knowledge_users u
            LEFT JOIN iam_user_service_access_states s ON s.tenant_id=u.tenant_id
              AND s.subject_id=u.sub_val AND s.client_id=%s
            WHERE u.tenant_id=%s AND u.user_id=%s AND u.lifecycle_status='ACTIVE'
              AND NOT EXISTS (
                SELECT 1 FROM iam_user_lifecycle_states l
                WHERE l.tenant_id=u.tenant_id AND l.subject_id=u.sub_val
                  AND (l.lifecycle_status<>'ACTIVE' OR l.user_version>u.user_version)
              )
              AND (NOT %s OR s.service_access_status='ACTIVE')
        """, (enforced, KNOWLEDGE_CLIENT_ID, KNOWLEDGE_TENANT_ID, owner, enforced))
        return cur.fetchone()

    def create(self, identity: Identity, sealed: bytes, waiting: bool, repeatable: bool) -> Task | None:
        with self.database().transaction() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('knowledge/tasks/admission'))")
            actor = self._actor(cur, identity.owner)
            if not actor:
                return None
            cur.execute(f"""
                SELECT count(*), count(*) FILTER (WHERE phase IN {_ACTIVE}),
                    count(*) FILTER (WHERE owner_id=%s AND phase IN {_ACTIVE})
                FROM knowledge_mcp_tasks
            """, (identity.owner,))
            retained, active, owned = cur.fetchone()
            if (retained >= self.limits.retained or active >= self.limits.active
                    or owned >= self.limits.per_owner):
                return None
            cur.execute(f"""
                INSERT INTO knowledge_mcp_tasks
                  (id, owner_id, user_version, access_version, tool, phase, sealed, input_key,
                   review_until, repeatable, expires_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,
                   CASE WHEN %s THEN clock_timestamp()+make_interval(secs => %s) END,
                   %s,clock_timestamp()+make_interval(secs => %s))
                RETURNING {_FIELDS}
            """, (identity.task_id, identity.owner, *actor, identity.tool, "input_required" if waiting else "queued",
                  sealed, uuid4() if waiting else None, waiting, self.limits.approval_seconds, repeatable,
                  self.limits.ttl_seconds))
            return _task(cur.fetchone())

    @staticmethod
    def _cancel(cur, task_id: UUID):
        cur.execute(f"""
            UPDATE knowledge_mcp_tasks SET phase='cancelled', sealed=NULL, {_CLEAR_INPUT}
            WHERE id=%s AND phase IN ('input_required','queued')
        """, (task_id,))

    def access(self, owner: str, task_id: UUID, action: Literal["get", "cancel"] | Decision) -> Task | None:
        with self.database().transaction() as cur:
            cur.execute(f"""
                SELECT {_FIELDS}, user_version, access_version, review_until <= clock_timestamp()
                FROM knowledge_mcp_tasks
                WHERE owner_id=%s AND id=%s AND expires_at>clock_timestamp() FOR UPDATE
            """, (owner, task_id))
            row = cur.fetchone()
            # A reactivated account cannot read a previous generation's
            # confirmation or result, even if the local ID was reused.
            if row is None or self._actor(cur, owner) != row[-3:-1]:
                return None
            task = _task(row[:-3])
            if action == "cancel" and task.phase is Phase.RUNNING:
                # A write past the claim boundary can still commit. Don't pretend
                # it was undone. A pure computation can discard its output.
                cur.execute("UPDATE knowledge_mcp_tasks SET cancel_requested=true WHERE id=%s", (task_id,))
                return task
            if action == "cancel" or row[-1]:
                self._cancel(cur, task_id)
            elif isinstance(action, Decision) and task.input_key == action.key:
                if action.accepted:
                    cur.execute(f"""
                        UPDATE knowledge_mcp_tasks SET phase='queued', {_CLEAR_INPUT}
                        WHERE id=%s AND review_until>clock_timestamp() AND expires_at>clock_timestamp()
                    """, (task_id,))
                    if not cur.rowcount:
                        self._cancel(cur, task_id)
                else:
                    self._cancel(cur, task_id)
            else:
                # Ignore obsolete response keys. They can never queue more work.
                return task
            cur.execute(f"SELECT {_FIELDS} FROM knowledge_mcp_tasks WHERE id=%s", (task_id,))
            return _task(cur.fetchone())

    def _maintain(self, cur):
        cur.execute("""
            DELETE FROM knowledge_mcp_tasks WHERE id IN (
                SELECT id FROM knowledge_mcp_tasks WHERE expires_at<=now()
                ORDER BY expires_at LIMIT 64 FOR UPDATE SKIP LOCKED
            )
        """)
        cur.execute(f"""
            UPDATE knowledge_mcp_tasks SET phase='cancelled', sealed=NULL, {_CLEAR_INPUT}
            WHERE phase='input_required' AND review_until<=now()
        """)
        # Unknown write outcomes require inspection. Only an explicitly
        # repeatable operation may retry once following a lost process.
        cur.execute("""
            UPDATE knowledge_mcp_tasks SET
              phase=CASE WHEN repeatable AND cancel_requested THEN 'cancelled'
                         WHEN repeatable AND attempts<2 THEN 'queued' ELSE 'failed' END,
              sealed=CASE WHEN repeatable AND NOT cancel_requested AND attempts<2 THEN sealed END,
              lease=NULL, lease_until=NULL, updated_at=clock_timestamp()
            WHERE phase='running' AND lease_until<=now()
        """)

    def claim(self) -> Claim | None:
        with self.database().transaction() as cur:
            # Idle servers only perform one bounded, read-only check. There
            # are no per-task timers or periodic writes to unexpired rows.
            cur.execute("""
                SELECT pg_try_advisory_xact_lock(hashtext('knowledge/tasks/worker'))
                WHERE EXISTS (
                    SELECT 1 FROM knowledge_mcp_tasks
                    WHERE phase='queued' OR expires_at<=now() OR review_until<=now() OR lease_until<=now()
                )
            """)
            lock = cur.fetchone()
            if not lock or not lock[0]:
                return None
            self._maintain(cur)
            cur.execute("""
                SELECT id, owner_id, tool, user_version, access_version, sealed
                FROM knowledge_mcp_tasks
                WHERE phase='queued' AND expires_at>now()
                  AND (SELECT count(*) FROM knowledge_mcp_tasks WHERE phase='running') < %s
                  AND EXISTS (SELECT 1 FROM iam_user_lifecycle_health
                              WHERE singleton AND last_seen_at > now()-interval '60 seconds')
                  AND (NOT %s OR EXISTS (SELECT 1 FROM iam_user_service_access_health
                              WHERE singleton AND last_seen_at > now()-interval '60 seconds'))
                ORDER BY updated_at LIMIT 1 FOR UPDATE SKIP LOCKED
            """, (self.limits.concurrent, is_service_access_enforcement_enabled()))
            job = cur.fetchone()
            if not job:
                return None
            key, owner, tool, version, access, sealed = job
            if self._actor(cur, owner) != (version, access):
                self._cancel(cur, key)
                return None
            lease = uuid4()
            cur.execute("""
                UPDATE knowledge_mcp_tasks SET phase='running', updated_at=clock_timestamp(),
                  attempts=attempts+1, lease=%s, lease_until=clock_timestamp()+make_interval(secs => %s)
                WHERE id=%s
            """, (lease, self.limits.lease_seconds, key))
            return Claim(Identity(owner, key, tool), sealed, lease)

    def finish(self, claim: Claim, result: bytes | None) -> None:
        with self.database().transaction() as cur:
            cur.execute("""
                UPDATE knowledge_mcp_tasks SET
                  phase=CASE WHEN cancel_requested AND repeatable THEN 'cancelled' ELSE %s END,
                  sealed=CASE WHEN cancel_requested AND repeatable THEN NULL ELSE %s::bytea END,
                  lease=NULL, lease_until=NULL, updated_at=clock_timestamp()
                WHERE id=%s AND owner_id=%s AND phase='running' AND lease=%s
            """, ("completed" if result else "failed", result, claim.identity.task_id,
                  claim.identity.owner, claim.lease))
