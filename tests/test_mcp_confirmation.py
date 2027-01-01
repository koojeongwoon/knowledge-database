"""Real SDK wire format, mocked side effects. No Redis, broker or external IAM access."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from src.api import confirmation
from src.core.config import current_user_config

VERSION = "2026-07-28"
SAVE = {"title": "DDD", "description": "구성", "content": "private details", "tags": ["design"]}
REVIEW = {"candidate_id": "edda922e-0ab8-4904-bb75-ab1f578130ba", "approved": True}


class Nonces:
    def __init__(self):
        self.items = {}

    def issue(self, owner, nonce, value, ttl):
        assert ttl == 300 and len(value) == 64
        self.items[(owner, nonce)] = value
        return True

    def consume(self, owner, nonce):
        return self.items.pop((owner, nonce), None)


@contextmanager
def fixture():
    with (patch("src.core.database.factory.DatabaseManager"),
          patch("src.core.database.schema.ensure_database_schema"),
          patch("src.core.event.lifecycle_consumer.IamUserLifecycleConsumer"),
          patch("src.core.event.service_access_consumer.IamServiceAccessConsumer")):
        from src.api import mcp_server as server

    state = SimpleNamespace(cache=Nonces(), calls=[], revision="first", owner="alice")
    def write(**kwargs):
        state.calls.append((current_user_config.get()["user_id"], kwargs))
        return "saved"

    def candidate(user, candidate_id):
        if user == "alice" and candidate_id == REVIEW["candidate_id"]:
            return dict(title="테스트", description="요약", candidate_type="concept", content_hash=state.revision)

    service = SimpleNamespace(pending_candidate=candidate, repository=SimpleNamespace(
        db_manager=SimpleNamespace(close=lambda: None)))
    with (patch.object(confirmation, "confirmation_store", return_value=state.cache),
          patch.object(confirmation, "create_learning_session_service", return_value=service),
          patch.object(server, "commit_wiki_knowledge", write),
          patch.object(server, "review_wiki_learning_knowledge_candidate", write)):
        state.app = server.mcp.streamable_http_app(host="0.0.0.0", json_response=True, stateless_http=True)
        state.server = server
        yield state


def run(scenario):
    async def main():
        with fixture() as state:
            async with (state.app.router.lifespan_context(state.app),
                        httpx.AsyncClient(transport=httpx.ASGITransport(app=state.app), base_url="http://test") as client):
                async def call(args=SAVE, *, name="commit_new_knowledge", capabilities=None, **params):
                    token = current_user_config.set({"user_id": state.owner})
                    try:
                        response = await client.post("/mcp", headers={
                            "accept": "application/json, text/event-stream", "mcp-method": "tools/call",
                            "mcp-name": name, "mcp-protocol-version": VERSION,
                        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                            "name": name, "arguments": args, **params,
                            "_meta": {"io.modelcontextprotocol/protocolVersion": VERSION,
                                      "io.modelcontextprotocol/clientInfo": {"name": "gateway", "version": "1"},
                                      "io.modelcontextprotocol/clientCapabilities": capabilities
                                      if capabilities is not None else {"elicitation": {"form": {}}}},
                        }})
                        body = response.json()
                        return body.get("result", body)
                    finally:
                        current_user_config.reset(token)
                await scenario(state, call)
    asyncio.run(main())


def reply(result, action="accept", content=None):
    value = {"action": action}
    if action == "accept":
        value["content"] = {"confirm": True} if content is None else content
    return {"requestState": result["requestState"], "inputResponses": {"confirm": value}}


def test_unavailable_confirmation_store_and_missing_principal_stop_before_write():
    async def scenario(state, call):
        state.owner = "SYSTEM"
        result = await call()
        assert result.get("isError") or "error" in result
        state.owner = "alice"
        with patch.object(state.cache, "issue", return_value=False):
            result = await call()
            assert result.get("isError") or "error" in result
        assert not state.cache.items and not state.calls
    run(scenario)


def test_candidate_review_requires_an_owned_pending_candidate_and_strict_boolean():
    async def scenario(state, call):
        for args in [dict(REVIEW, approved="true"), dict(REVIEW, approved=1), dict(REVIEW, candidate_id="other")]:
            result = await call(args, name="review_learning_knowledge_candidate")
            assert result.get("isError") or "error" in result
        state.owner = "bob"
        result = await call(REVIEW, name="review_learning_knowledge_candidate")
        assert result.get("isError") or "error" in result
        assert "테스트" not in str(result)
        assert not state.cache.items and not state.calls
    run(scenario)


def test_save_e2e_and_duplicate_replay():
    async def scenario(state, call):
        tools = await state.server.mcp.list_tools()
        assert len(tools) == 23 and all("ctx" not in tool.input_schema.get("properties", {}) for tool in tools)
        first = await call()
        assert first.get("resultType") == "input_required", first
        assert not state.calls
        form = first["inputRequests"]["confirm"]
        assert form["method"] == "elicitation/create" and form["params"]["mode"] == "form"
        assert "비공개" in form["params"]["message"]
        args = reply(first)
        done, duplicate = await asyncio.gather(call(**args), call(**args))
        assert sum(r.get("structuredContent") == {"result": "saved"} for r in [done, duplicate]) == 1, (done, duplicate)
        assert len(state.calls) == 1 and state.calls[0][0] == "alice"
        assert state.calls[0][1]["client_request_id"].startswith("confirmation:")
        assert not state.cache.items
    run(scenario)


def test_decline_cancel_and_untrusted_or_stale_answers_never_write():
    async def scenario(state, call):
        for action, content in [("cancel", None), ("decline", None), ("accept", {"confirm": False}),
                                ("accept", {"confirm": "true"}), ("accept", {"confirm": 1})]:
            first = await call()
            await call(**reply(first, action, content))
            await call(**reply(first))
        for caps in [{}, {"elicitation": {"url": {}}}]:
            rejected = await call(capabilities=caps)
            assert rejected.get("isError") or "error" in rejected
        await call(inputResponses={"confirm": {"action": "accept", "content": {"confirm": True}}})
        first = await call()
        state.owner = "bob"
        await call(**reply(first))
        state.owner = "alice"
        await call(dict(SAVE, visibility="public", topic_name="x", topic_update_text="y"), **reply(first))
        await call(dict(SAVE, content="other"), **reply(first))
        assert len(state.cache.items) == 1
        state.cache.items.clear()
        await call(**reply(first))
        assert not state.calls
    run(scenario)


def test_learning_review_binds_candidate_and_explicit_decision():
    async def scenario(state, call):
        async def review(approved=True, **params):
            return await call(dict(REVIEW, approved=approved), name="review_learning_knowledge_candidate", **params)
        first = await review()
        assert "테스트" in first["inputRequests"]["confirm"]["params"]["message"]
        assert not state.calls
        await review(False, **reply(first))
        state.revision = "changed"
        await review(**reply(first))
        assert not state.calls
        await review(**reply(await review(), "decline"))
        assert not state.calls
        for approve in (True, False):
            first = await review(approve)
            await review(approve, **reply(first))
        assert [event[1]["approved"] for event in state.calls] == [True, False]
        assert all(event[1]["candidate_id"] == REVIEW["candidate_id"] for event in state.calls)
    run(scenario)


def test_public_changes_require_visible_text_and_stable_id():
    async def scenario(state, call):
        params = dict(SAVE, visibility="public", topic_name="공통 개념", topic_update_text="공개 문구",
                      client_request_id="request-1")
        first = await call(params)
        message = first["inputRequests"]["confirm"]["params"]["message"]
        assert "공개 문구" in message and "공통 개념" in message and "design" in message
        await call(params, **reply(first))
        assert state.calls[0][1]["client_request_id"] == "request-1"
        assert state.calls[0][1]["visibility"] == "public"
    run(scenario)
    with pytest.raises(ToolError):
        confirmation.save_question("t", "d", [], "c", "topic", "x" * 1001, "public")
    for tags, text in [(["x" * 257], "ok"), (["tag"] * 33, "ok"), (["tag"], "hidden\u202econtent")]:
        with pytest.raises(ToolError):
            confirmation.save_question("t", "d", tags, "c", "topic", text, "public")
    private = confirmation.save_question("t", "d", [], "body", "new topic", None, "private")
    assert "new topic" in private.message
