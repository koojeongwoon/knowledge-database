"""Application ports. Submitted work never captures a request, token or database connection."""
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID, uuid4

from src.tasks.domain import CapacityExceeded, Claim, Decision, Identity, Limits, Phase, Task, UnavailableTask


class Repository(Protocol):
    def create(self, identity: Identity, sealed: bytes, waiting: bool, repeatable: bool) -> Task | None: ...
    def access(self, owner: str, task_id: UUID, action: Literal["get", "cancel"] | Decision) -> Task | None: ...
    def claim(self) -> Claim | None: ...
    def finish(self, claim: Claim, result: bytes | None) -> None: ...


class Codec(Protocol):
    def seal(self, identity: Identity, purpose: str, data: dict, limit: int) -> bytes: ...
    def open(self, identity: Identity, purpose: str, sealed: bytes) -> dict: ...


@dataclass(frozen=True)
class Operation:
    validate: Callable[[dict], dict]
    execute: Callable[[Identity, dict], dict]
    confirmation: Callable[[dict], dict] | None = None
    repeatable: bool = False


class TaskService:
    def __init__(self, repository: Repository, codec: Codec,
                 act_as: Callable[[str], AbstractContextManager], limits: Limits = Limits()):
        self.repository = repository
        self.codec = codec
        self.limits = limits
        self.act_as = act_as
        self.operations: dict[str, Operation] = {}

    def submit(self, owner: str, tool: str, arguments: dict) -> Task:
        op = self.operations[tool]
        identity = Identity(owner, uuid4(), tool)
        args = op.validate(arguments)
        prompt = op.confirmation(args) if op.confirmation else None
        sealed = self.codec.seal(identity, "command", {"args": args, "prompt": prompt}, self.limits.payload_bytes)
        task = self.repository.create(identity, sealed, prompt is not None, op.repeatable)
        if not task:
            raise CapacityExceeded()
        return task

    def access(self, owner: str, task_id: UUID, action: Literal["get", "cancel"] | Decision) -> Task:
        task = self.repository.access(owner, task_id, action)
        if task is None:
            raise UnavailableTask()
        return task

    def details(self, task: Task) -> dict:
        if task.phase is Phase.WAITING and task.sealed and task.input_key:
            prompt = self.codec.open(task.identity, "command", task.sealed)["prompt"]
            return {"inputRequests": {str(task.input_key): prompt["request"]}}
        if task.phase is Phase.COMPLETED and task.sealed:
            return {"result": self.codec.open(task.identity, "result", task.sealed)}
        if task.phase is Phase.FAILED:
            return {"error": {"code": -32603, "message": task.phase.message}}
        return {}

    def process_one(self) -> bool:
        claim = self.repository.claim()
        if not claim:
            return False
        result = None
        try:
            identity = claim.identity
            operation = self.operations[identity.tool]
            command = self.codec.open(identity, "command", claim.sealed)
            args = operation.validate(command["args"])
            # Re-read the owned pending candidate and compare its revision as
            # well as everything the user saw. Changed work needs fresh consent.
            with self.act_as(identity.owner):
                current = operation.confirmation(args) if operation.confirmation else None
                if command["prompt"] != current:
                    answer = tool_error("확인한 내용이 변경되어 실행하지 않았습니다. 다시 확인해 주세요.")
                else:
                    answer = operation.execute(identity, args)
            try:
                result = self.codec.seal(identity, "result", answer, self.limits.result_bytes)
            except ValueError:
                result = self.codec.seal(identity, "result", tool_error(
                    "결과가 보관 한도를 초과했습니다. 재시도 전에 처리 내역을 확인하세요."
                ), self.limits.result_bytes)
        except Exception:
            # An unknown outcome must not expose an exception or re-run a write.
            result = None
        self.repository.finish(claim, result)
        return True


def tool_error(message: str) -> dict:
    return {"resultType": "complete", "isError": True, "content": [{"type": "text", "text": message}]}
