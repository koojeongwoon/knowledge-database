"""Real MCP SDK requests, isolated PG schemas, no external IAM, storage or LLM."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from src.api.mcp_tasks import EXTENSION, KnowledgeTasks, _acting_as, _decision, create_tasks
from src.api_keys.auth import KNOWLEDGE_CLIENT_ID, KNOWLEDGE_TENANT_ID
from src.core.config import current_user_config
from src.tasks.codec import TaskCodec
from src.tasks.domain import Decision, Identity, Limits, Phase
from src.tasks.postgres import PostgresTasks
from src.tasks.service import TaskService
from tests.test_library_postgres import URL, Database, database
from tests.test_mcp_confirmation import VERSION, SAVE, REVIEW, fixture

CAPS = {"extensions": {EXTENSION: {}}, "elicitation": {"form": {}}}
KEY = "unit-test-key"
requires_db = pytest.mark.skipif(not URL, reason="requires disposable database")


@pytest.fixture
def owned(database, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_SERVICE_ACCESS_ENFORCEMENT_ENABLED", "false")
    with database.cursor() as cur:
        cur.execute("TRUNCATE knowledge_mcp_tasks")
        cur.execute("UPDATE iam_user_lifecycle_health SET last_seen_at=now()")
        for user in ("alice", "bob"):
            cur.execute("""
                INSERT INTO knowledge_users(user_id, sub_val, tenant_id) VALUES (%s,%s,%s)
                ON CONFLICT (user_id) DO UPDATE SET lifecycle_status='ACTIVE', user_version=1
            """, (user, "sub-" + user, KNOWLEDGE_TENANT_ID))
    return database


def _service(server, limits=Limits()):
    service = TaskService(PostgresTasks(Database, limits), TaskCodec(KEY), _acting_as, limits)
    tasks = KnowledgeTasks(service)
    server.register_task_tools(tasks)
    return tasks


@asynccontextmanager
async def _sdk(state, tasks):
    mcp = MCPServer("knowledge", extensions=[tasks])
    for tool in (state.server.commit_new_knowledge, state.server.review_learning_knowledge_candidate,
                 state.server.prepare_learning_session, state.server.run_database_indexing):
        mcp.tool(name=tool.__name__)(tool)
    app = mcp.streamable_http_app(host="0.0.0.0", json_response=True, stateless_http=True)
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client):
        async def send(method, params, *, caps=CAPS, user="alice", header=None):
            headers = {"accept": "application/json, text/event-stream", "mcp-method": method,
                       "mcp-protocol-version": VERSION}
            if method != "server/discover":
                headers["mcp-name"] = header or params.get("name") or params["taskId"]
            with _acting_as(user):
                response = await client.post("/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": {
                        **params, "_meta": {"io.modelcontextprotocol/protocolVersion": VERSION,
                                            "io.modelcontextprotocol/clientInfo": {"name": "gateway", "version": "1"},
                                            "io.modelcontextprotocol/clientCapabilities": caps},
                    },
                })
            body = response.json()
            return body.get("result", body)

        yield send


def _answer(task_id, key, value=True):
    return {"taskId": task_id, "inputResponses": {key: {"action": "accept", "content": {"confirm": value}}}}


def test_task_advertisement_requires_a_persistent_key_and_enabled_feature(monkeypatch):
    monkeypatch.delenv("SETTINGS_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("KNOWLEDGE_MCP_TASKS_ENABLED", "true")
    assert create_tasks() is None
    monkeypatch.setenv("SETTINGS_ENCRYPTION_KEY", KEY)
    assert isinstance(create_tasks(), KnowledgeTasks)
    monkeypatch.setenv("KNOWLEDGE_MCP_TASKS_ENABLED", "false")
    assert create_tasks() is None


def test_codec_is_bound_to_owner_operation_identity_and_purpose():
    from cryptography.fernet import InvalidToken
    identity = Identity("alice", uuid4(), "save")
    codec = TaskCodec(KEY)
    sealed = codec.seal(identity, "command", {"value": "private text"}, 100)
    assert b"private text" not in sealed
    assert TaskCodec(KEY).open(identity, "command", sealed) == {"value": "private text"}
    for target in (Identity("bob", identity.task_id, "save"), Identity("alice", uuid4(), "save"),
                   Identity("alice", identity.task_id, "review")):
        with pytest.raises(InvalidToken):
            codec.open(target, "command", sealed)
    with pytest.raises(InvalidToken):
        codec.open(identity, "result", sealed)
    with pytest.raises(ValueError):
        codec.seal(identity, "command", {"value": "가" * 50}, 100)


def test_confirmation_is_one_strict_boolean_or_a_decline():
    key = uuid4()
    assert _decision({str(key): {"action": "decline"}}) == Decision(key, False)
    assert _decision({str(key): {"action": "cancel"}}) == Decision(key, False)
    assert _decision(_answer("", key.hex)["inputResponses"]) == "get"
    for value in ("true", 1, None, [], {}):
        with pytest.raises(ValueError):
            _decision(_answer("", str(key), value)["inputResponses"])


@requires_db
def test_durable_confirmation_and_sdk_wire(owned):
    async def scenario():
        with fixture() as state:
            tasks = _service(state.server)
            async with _sdk(state, tasks) as send:
                discovery = await send("server/discover", {})
                assert EXTENSION in discovery["capabilities"]["extensions"]
                call = {"name": "commit_new_knowledge", "arguments": SAVE}
                no_form = {"extensions": {EXTENSION: {}}}
                assert (await send("tools/call", call, caps=no_form))["error"]["code"] == -32021
                created = await send("tools/call", call)
                assert created.get("resultType") == "task", created
                assert created["status"] == "input_required"
                task_id = created["taskId"]
                key = {"taskId": task_id}
                assert not state.calls and not tasks.service.process_one()
                assert (await send("tasks/get", key, user="bob"))["error"]["code"] == -32602
                assert (await send("tasks/get", key, caps={}))["error"]["code"] == -32021
                assert "error" in await send("tasks/get", key, header="different")
                ask = await send("tasks/get", key)
                assert ask["resultType"] == "complete"
                nonce, request = next(iter(ask["inputRequests"].items()))
                assert request["method"] == "elicitation/create"
                assert "private details" in request["params"]["message"]
                assert (await send("tasks/get", key, caps=no_form))["error"]["code"] == -32021
                assert (await send("tasks/update", _answer(task_id, nonce), caps=no_form))["error"]["code"] == -32021
                assert (await send("tasks/cancel", key, user="bob"))["error"]["code"] == -32602
                assert (await send("tasks/update", _answer(task_id, nonce, "yes")))["error"]["code"] == -32602
                assert (await send("tasks/update", _answer(task_id, nonce), user="bob"))["error"]["code"] == -32602
                assert (await send("tasks/update", _answer(task_id, str(uuid4()))))["resultType"] == "complete"
                assert not tasks.service.process_one()
            # Recreate application objects before approval, execution and polling.
            resumed = _service(state.server)
            async with _sdk(state, resumed) as send:
                assert (await send("tasks/get", key))["inputRequests"] == ask["inputRequests"]
                for _ in range(2):
                    ack = await send("tasks/update", _answer(task_id, nonce))
                    assert ack.get("resultType") == "complete", ack
                assert (await send("tasks/get", key))["status"] == "working"
                assert _service(state.server).service.process_one()
                assert not resumed.service.process_one()
                assert len(state.calls) == 1
                assert state.calls[0][0] == "alice"
                assert state.calls[0][1]["client_request_id"] == "task:" + task_id
                result = await send("tasks/get", key)
                assert result["status"] == "completed" and result["result"]["content"][0]["text"] == "saved"
                await send("tasks/cancel", key)
                assert (await send("tasks/get", key))["status"] == "completed"
                assert (current_user_config.get() or {}).get("user_id") != "alice"
                with owned.cursor() as cur:
                    cur.execute("SELECT sealed, input_key FROM knowledge_mcp_tasks WHERE id=%s", (task_id,))
                    sealed, old_key = cur.fetchone()
                    assert old_key is None and b"private details" not in sealed and b"saved" not in sealed
    asyncio.run(scenario())


@requires_db
def test_declined_expired_changed_cancelled_and_revoked_never_write(owned):
    async def scenario():
        with fixture() as state:
            tasks = _service(state.server)
            async with _sdk(state, tasks) as send:
                for mode in ("declined", "expired", "cancelled", "changed", "revoked"):
                    created = await send("tools/call", {"name": "review_learning_knowledge_candidate", "arguments": REVIEW})
                    task_id = created["taskId"]
                    key = {"taskId": task_id}
                    ask = await send("tasks/get", key)
                    nonce = next(iter(ask["inputRequests"]))
                    if mode == "cancelled":
                        await send("tasks/cancel", key)
                    if mode == "expired":
                        with owned.cursor() as cur:
                            cur.execute("UPDATE knowledge_mcp_tasks SET review_until=now()-interval '1 second'")
                    await send("tasks/update", _answer(task_id, nonce, mode != "declined"))
                    if mode == "changed":
                        state.revision = "changed"
                    if mode == "revoked":
                        with owned.cursor() as cur:
                            cur.execute("UPDATE knowledge_users SET lifecycle_status='BLOCKED' WHERE user_id='alice'")
                    tasks.service.process_one()
                    result = await send("tasks/get", key)
                    if mode == "revoked":
                        assert result["error"]["code"] == -32602
                        with owned.cursor() as cur:
                            cur.execute("SELECT phase, sealed FROM knowledge_mcp_tasks WHERE id=%s", (task_id,))
                            assert cur.fetchone() == ("cancelled", None)
                    elif mode == "changed":
                        assert result["status"] == "completed" and result["result"]["isError"]
                    else:
                        assert result["status"] == "cancelled"
                    assert not state.calls
    asyncio.run(scenario())


@requires_db
def test_inactive_or_reissued_identity_loses_access_to_old_prompts_and_results(owned, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_SERVICE_ACCESS_ENFORCEMENT_ENABLED", "true")
    repo = PostgresTasks(Database)
    with owned.cursor() as cur:
        cur.execute("UPDATE iam_user_service_access_health SET last_seen_at=now()")
        cur.execute("""
            INSERT INTO iam_user_service_access_states
              (tenant_id,subject_id,client_id,service_access_status,access_version,last_event_id)
            VALUES (%s,'sub-alice',%s,'ACTIVE',3,'test')
            ON CONFLICT (tenant_id,subject_id,client_id) DO UPDATE SET
              service_access_status='ACTIVE',access_version=3
        """, (KNOWLEDGE_TENANT_ID, KNOWLEDGE_CLIENT_ID))
    first = Identity("alice", uuid4(), "process")
    second = Identity("alice", uuid4(), "process")
    assert repo.create(first, b"command", False, True)
    pending = repo.create(second, b"command", True, False)
    repo.finish(repo.claim(), b"result")
    assert repo.access("alice", first.task_id, "get").sealed == b"result"
    with owned.cursor() as cur:
        cur.execute("UPDATE iam_user_service_access_states SET access_version=4 WHERE subject_id='sub-alice'")
    assert repo.access("alice", first.task_id, "get") is None
    assert repo.access("alice", second.task_id, Decision(pending.input_key, True)) is None
    third = Identity("alice", uuid4(), "process")
    assert repo.create(third, b"command", True, False)
    with owned.cursor() as cur:
        cur.execute("UPDATE knowledge_users SET user_version=user_version+1 WHERE user_id='alice'")
    assert repo.access("alice", third.task_id, "get") is None
    assert repo.claim() is None


@requires_db
def test_stale_iam_delays_claim_and_cancelling_a_running_write_reports_the_actual_outcome(owned):
    repo = PostgresTasks(Database)
    identity = Identity("alice", uuid4(), "save")
    assert repo.create(identity, b"command", False, False)
    with owned.cursor() as cur:
        cur.execute("UPDATE iam_user_lifecycle_health SET last_seen_at=now()-interval '2 minutes'")
    assert repo.claim() is None
    assert repo.access("alice", identity.task_id, "get").phase is Phase.QUEUED
    with owned.cursor() as cur:
        cur.execute("UPDATE iam_user_lifecycle_health SET last_seen_at=now()")
    running = repo.claim()
    assert running and repo.access("alice", identity.task_id, "cancel").phase is Phase.RUNNING
    repo.finish(running, b"committed")
    assert repo.access("alice", identity.task_id, "get").phase is Phase.COMPLETED
    assert repo.claim() is None


@requires_db
def test_capacity_and_stale_claim_fencing(owned):
    limits = Limits(active=3, per_owner=2, retained=4)
    repo = PostgresTasks(Database, limits)

    def create(actor="alice", repeatable=True):
        return repo.create(Identity(actor, uuid4(), "process"), b"sealed", False, repeatable)

    with ThreadPoolExecutor(max_workers=4) as workers:
        assert sum(bool(t) for t in workers.map(lambda _: create(), range(6))) == 2
    third = create("bob", False)
    assert third and not create("bob")
    old = repo.claim()
    assert old
    with owned.cursor() as cur:
        cur.execute("UPDATE knowledge_mcp_tasks SET lease_until=now()-interval '1 second' WHERE phase='running'")
    other = repo.claim()
    assert other and old.identity != other.identity
    repo.finish(old, b"stale")
    assert repo.access("alice", old.identity.task_id, "get").phase is Phase.QUEUED
    repo.finish(other, b"result")
    uncertain = repo.claim()
    assert uncertain.identity == third.identity
    with owned.cursor() as cur:
        cur.execute("UPDATE knowledge_mcp_tasks SET lease_until=now()-interval '1 second' WHERE phase='running'")
    retry = repo.claim()
    assert retry and retry.identity == old.identity and retry.lease != old.lease
    assert repo.access("bob", uncertain.identity.task_id, "get").phase is Phase.FAILED
    repo.access("alice", retry.identity.task_id, "cancel")
    repo.finish(retry, b"discard")
    assert repo.access("alice", retry.identity.task_id, "get").phase is Phase.CANCELLED
    with owned.cursor() as cur:
        cur.execute("UPDATE knowledge_mcp_tasks SET expires_at=now()-interval '1 second'")
    assert not repo.access("alice", retry.identity.task_id, "get")
    assert repo.claim() is None
    with owned.cursor() as cur:
        cur.execute("SELECT count(*) FROM knowledge_mcp_tasks")
        assert cur.fetchone() == (0,)


@requires_db
def test_bounded_commands_and_results_do_not_retry_or_return_private_data(owned):
    async def scenario():
        with fixture() as state, patch.object(state.server, "prepare_wiki_learning_session") as prepare:
            tasks = _service(state.server)
            async with _sdk(state, tasks) as send:
                oversize = {**SAVE, "content": "가" * 50_000}
                rejected = await send("tools/call", {"name": "commit_new_knowledge", "arguments": oversize})
                assert rejected["isError"] and "taskId" not in rejected and not state.calls
                with owned.cursor() as cur:
                    cur.execute("SELECT count(*) FROM knowledge_mcp_tasks")
                    assert cur.fetchone() == (0,)
                for answer in ("private" * 50_000, json.dumps({"success": False, "error": "private details"})):
                    prepare.return_value = answer
                    task = await send("tools/call", {"name": "prepare_learning_session", "arguments": {"topic": "DDD"}})
                    assert tasks.service.process_one()
                    reply = await send("tasks/get", {"taskId": task["taskId"]})
                    assert reply["status"] == "completed" and reply["result"]["isError"]
                    assert "private" not in json.dumps(reply)
                assert not tasks.service.process_one()
                assert prepare.call_count == 2
    asyncio.run(scenario())


@requires_db
def test_long_operation_and_non_task_fallback_keep_existing_tool_contract(owned):
    async def scenario():
        with fixture() as state, patch.object(state.server, "prepare_wiki_learning_session") as prepare, \
                patch.object(state.server, "run_wiki_indexing", return_value="ordinary") as original:
            prepare.return_value = json.dumps({"success": True, "data": {"summary": "lesson"}})
            tasks = _service(state.server)
            async with _sdk(state, tasks) as send:
                regular = await send("tools/call", {"name": "run_database_indexing", "arguments": {"file_paths": ["qa/test.md"]}})
                assert regular["resultType"] == "complete"
                original.assert_called_once_with(file_paths=["qa/test.md"])
                call = {"name": "prepare_learning_session", "arguments": {"topic": "DDD"}}
                fallback = await send("tools/call", call, caps={})
                assert fallback["resultType"] == "complete"
                queued = await send("tools/call", call)
                assert queued["status"] == "working"
                assert prepare.call_count == 1
                assert tasks.service.process_one()
                final = await send("tasks/get", {"taskId": queued["taskId"]})
                assert final["status"] == "completed"
                for field in ("content", "structuredContent", "isError"):
                    assert final["result"].get(field) == fallback.get(field)
                assert prepare.call_count == 2
    asyncio.run(scenario())
