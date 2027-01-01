"""Domain values shared by the MCP adapter, task service and durable queue."""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from uuid import UUID


class Phase(str, Enum):
    WAITING = "input_required"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def status(self) -> str:
        return "working" if self in (Phase.QUEUED, Phase.RUNNING) else self.value

    @property
    def message(self) -> str:
        return {
            Phase.WAITING: "사용자 확인 대기",
            Phase.QUEUED: "실행 대기",
            Phase.RUNNING: "처리 중",
            Phase.COMPLETED: "처리 완료",
            Phase.FAILED: "실행 상태를 확인할 수 없습니다. 재시도 전에 결과를 확인하세요.",
            Phase.CANCELLED: "취소됨",
        }[self]


@dataclass(frozen=True)
class Limits:
    active: int = 64
    per_owner: int = 8
    retained: int = 1024
    concurrent: int = 2
    ttl_seconds: int = 86400
    approval_seconds: int = 300
    lease_seconds: int = 900
    payload_bytes: int = 128 * 1024
    result_bytes: int = 256 * 1024


@dataclass(frozen=True)
class Identity:
    owner: str
    task_id: UUID
    tool: str

    def __post_init__(self):
        if not self.owner or self.owner == "SYSTEM":
            raise ValueError("A verified Knowledge account is required")


@dataclass(frozen=True)
class Task:
    identity: Identity
    phase: Phase
    created: datetime
    updated: datetime
    expires: datetime
    input_key: UUID | None = None
    # Opaque at rest. Either the command or the output, never both.
    sealed: bytes | None = None


@dataclass(frozen=True)
class Decision:
    key: UUID
    accepted: bool


@dataclass(frozen=True)
class Claim:
    identity: Identity
    sealed: bytes
    lease: UUID


class CapacityExceeded(Exception):
    pass


class UnavailableTask(Exception):
    pass
