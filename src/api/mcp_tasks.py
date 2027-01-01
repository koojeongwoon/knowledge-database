"""MCP 2026-07-28 Tasks extension. The standard tools are the only entry points."""
import json
import logging
import os
from contextlib import contextmanager
from typing import Any, Literal
from uuid import UUID

import anyio
from mcp import MCPError, Method
from mcp.server.extension import Extension
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import func_metadata
from mcp.types import RequestParams, Result
from pydantic import Field, ValidationError

from src.api.blocking import mcp_work_pool
from src.api.confirmation import Question, owner, review_question, save_question
from src.core.config import current_user_config
from src.core.database.factory import DatabaseManager
from src.tasks.codec import TaskCodec
from src.tasks.domain import CapacityExceeded, Decision, Identity, Task, UnavailableTask
from src.tasks.postgres import PostgresTasks
from src.tasks.service import Operation, TaskService, tool_error

EXTENSION = "io.modelcontextprotocol/tasks"
VERSIONS = frozenset({"2026-07-28"})
logger = logging.getLogger(__name__)


class TaskParams(RequestParams):
    task_id: UUID = Field(alias="taskId")


class UpdateParams(TaskParams):
    answers: dict[str, dict[str, Any]] = Field(alias="inputResponses", max_length=4)


class Acknowledgement(Result):
    result_type: Literal["complete"] = "complete"


class TaskDetails(Acknowledgement):
    task_id: str
    status: Literal["working", "input_required", "completed", "failed", "cancelled"]
    status_message: str
    created_at: str
    last_updated_at: str
    ttl_ms: int
    poll_interval_ms: int
    result: dict | None = None
    error: dict | None = None
    input_requests: dict | None = None


def _negotiated(ctx) -> bool:
    caps = ctx.session.client_capabilities
    return ctx.protocol_version in VERSIONS and bool(caps and EXTENSION in (caps.extensions or {}))


def _form(ctx) -> bool:
    caps = ctx.session.client_capabilities
    modes = caps.elicitation if caps else None
    return modes is not None and (modes.form is not None or modes.url is None)


def _require(ctx, form=False):
    if not _negotiated(ctx) or (form and not _form(ctx)):
        needed = {"extensions": {EXTENSION: {}}}
        if form:
            needed["elicitation"] = {"form": {}}
        raise MCPError(code=-32021, message="Missing required client capability",
                       data={"requiredCapabilities": needed})


def _wire(task: Task, creation=False) -> dict:
    return {
        "resultType": "task" if creation else "complete", "taskId": str(task.identity.task_id),
        "status": task.phase.status, "statusMessage": task.phase.message,
        "createdAt": task.created.isoformat(), "lastUpdatedAt": task.updated.isoformat(),
        "ttlMs": int((task.expires - task.created).total_seconds() * 1000), "pollIntervalMs": 3000,
    }


def _decision(answers: dict) -> Decision | str:
    # There is exactly one outstanding confirmation for these operations.
    if len(answers) != 1:
        raise ValueError("Expected one answer")
    key, answer = next(iter(answers.items()))
    try:
        nonce = UUID(key)
    except ValueError:
        return "get"  # Obsolete keys have no effects.
    if str(nonce) != key:
        return "get"
    if answer == {"action": "cancel"} or answer == {"action": "decline"}:
        return Decision(nonce, False)
    content = answer.get("content")
    if (set(answer) != {"action", "content"} or answer["action"] != "accept"
            or not isinstance(content, dict) or set(content) != {"confirm"} or type(content["confirm"]) is not bool):
        raise ValueError("Invalid confirmation")
    return Decision(nonce, content["confirm"])


@contextmanager
def _acting_as(user_id: str):
    context = current_user_config.set({"user_id": user_id})
    try:
        yield
    finally:
        current_user_config.reset(context)


def _prompt(question: Question) -> dict:
    return {"digest": question.digest, "request": {"method": "elicitation/create", "params": {
        "mode": "form", "message": question.message, "requestedSchema": {
            "type": "object", "required": ["confirm"],
            "properties": {"confirm": {"type": "boolean", "title": question.confirm_label}},
        },
    }}}


def confirm_save(args: dict) -> dict:
    return _prompt(save_question(args["title"], args["description"], args["tags"], args["content"],
                                 args["topic_name"], args["topic_update_text"], args["visibility"] or "private"))


def confirm_review(args: dict) -> dict:
    return _prompt(review_question(args["candidate_id"], args["approved"], args["note"]))


class KnowledgeTasks(Extension):
    identifier = EXTENSION

    def __init__(self, service: TaskService):
        self.service = service

    def register(self, tool, execute, *, confirmation=None, repeatable=False):
        # Use the public tool's actual argument defaults, types and result
        # conversion, including structuredContent. Do not trust arbitrary names.
        metadata = func_metadata(tool, skip_names=("ctx",))

        def validate(args):
            if not args.keys() <= metadata.arg_model.model_fields.keys():
                raise ValueError("Unknown argument")
            return metadata.validate_arguments(args)

        def run(identity: Identity, args: dict) -> dict:
            result = execute(identity, args)
            try:
                parsed = json.loads(result)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict) and parsed.get("success") is False:
                # No exception trace, storage diagnostics or credentials in the result.
                return tool_error("요청한 처리를 완료하지 못했습니다. 처리 내역을 확인해 주세요.")
            converted = metadata.convert_result(result)
            return {**converted.model_dump(by_alias=True, mode="json", exclude_none=True), "resultType": "complete"}

        self.service.operations[tool.__name__] = Operation(validate, run, confirmation, repeatable)

    def methods(self):
        return [
            Method(name, params, TaskDetails if name == "tasks/get" else Acknowledgement, name_param="taskId").server_binding(
                self._control, protocol_versions=VERSIONS
            ) for name, params in [
                ("tasks/get", TaskParams), ("tasks/cancel", TaskParams), ("tasks/update", UpdateParams),
            ]
        ]

    async def intercept_tool_call(self, params, ctx, call_next):
        operation = self.service.operations.get(params.name)
        if (not operation or not _negotiated(ctx) or params.request_state is not None
                or params.input_responses is not None):
            return await call_next(ctx)
        _require(ctx, form=operation.confirmation is not None)
        try:
            task = await mcp_work_pool.run(self.service.submit, owner(), params.name, params.arguments or {})
            return _wire(task, creation=True)
        except CapacityExceeded:
            return tool_error("작업 한도에 도달했거나 실행 권한이 없습니다. 잠시 후 다시 확인해 주세요.")
        except (ToolError, ValidationError, ValueError):
            return tool_error("작업 입력과 확인 대상을 점검해 주세요.")

    async def _control(self, ctx, params: TaskParams):
        _require(ctx, form=isinstance(params, UpdateParams))
        try:
            if isinstance(params, UpdateParams):
                action = _decision(params.answers)
            else:
                action = "cancel" if ctx.method == "tasks/cancel" else "get"
            task = await mcp_work_pool.run(self.service.access, owner(), params.task_id, action)
            if ctx.method != "tasks/get":
                return Acknowledgement()
            if task.input_key:
                _require(ctx, form=True)
            details = await mcp_work_pool.run(self.service.details, task)
            return TaskDetails.model_validate({**_wire(task), **details})
        except (UnavailableTask, ToolError, ValueError):
            raise MCPError(code=-32602, message="Invalid task or input") from None


def create_tasks() -> KnowledgeTasks | None:
    # No ephemeral key: accepting work that cannot be restored would lose it.
    key = os.getenv("SETTINGS_ENCRYPTION_KEY", "").strip()
    if not key or os.getenv("KNOWLEDGE_MCP_TASKS_ENABLED", "true").strip().lower() not in {"1", "true", "yes"}:
        return None
    return KnowledgeTasks(TaskService(PostgresTasks(DatabaseManager), TaskCodec(key), _acting_as))


class TaskRuntime:
    """One supervised loop per ASGI process, never one timer/thread per task."""

    def __init__(self, app, tasks: KnowledgeTasks | None):
        self.app = app
        self.tasks = tasks

    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan" or self.tasks is None:
            return await self.app(scope, receive, send)
        async with anyio.create_task_group() as group:
            group.start_soon(self._work)
            try:
                await self.app(scope, receive, send)
            finally:
                group.cancel_scope.cancel()

    async def _work(self):
        while True:
            try:
                # The synchronous work finishes before this slot is reused.
                if not await anyio.to_thread.run_sync(self.tasks.service.process_one):
                    await anyio.sleep(3)
            except Exception as error:
                logger.warning("MCP task poll failed type=%s", type(error).__name__)
                await anyio.sleep(10)
