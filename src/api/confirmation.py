"""Request-scoped MCP confirmation. No database handle or worker waits for a person."""
import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass
from typing import Protocol

from mcp.server.mcpserver import Context, RequestStateSecurity
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
from mcp_types.version import is_version_at_least

from src.api.blocking import mcp_work_pool
from src.core.cache.confirmations import confirmation_store
from src.core.config import current_user_config
from src.learning.composition import create_learning_session_service

TTL_SECONDS = 300


class ConfirmationStore(Protocol):
    def issue(self, owner: str, nonce: str, digest: str, ttl: int) -> bool: ...
    def consume(self, owner: str, nonce: str) -> str | None: ...


def owner() -> str:
    value = (current_user_config.get() or {}).get("user_id")
    if not value or value == "SYSTEM":
        raise ToolError("로그인한 사용자만 확인할 수 있습니다.")
    return str(value)


def state_security() -> RequestStateSecurity:
    # SDK seals method, arguments, expiry, principal and audience. A random
    # process key makes outstanding prompts fail closed across a restart.
    key = os.environ.get("KNOWLEDGE_MCP_STATE_KEY") or secrets.token_bytes(32)
    return RequestStateSecurity(keys=[key], ttl=TTL_SECONDS, bind_principal=lambda _: owner(),
                                audience="knowledge-mcp-confirmation-v1")


def _field(value: str | None, limit: int = 160) -> str:
    text = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", " ", (value or "")[:limit])
    return (text.strip() or "없음") + ("…" if len(value or "") > limit else "")


@dataclass(frozen=True)
class Question:
    message: str
    confirm_label: str
    revision: str = ""

    @property
    def digest(self) -> str:
        return hashlib.sha256(f"{self.message}\n{self.confirm_label}\n{self.revision}".encode()).hexdigest()


def save_question(title: str, description: str, tags: list[str], content: str,
                  topic_name: str | None, topic_update: str | None, visibility: str) -> Question:
    if visibility not in {"private", "public"}:
        raise ToolError("저장 범위를 확인해 주세요.")
    public = visibility == "public"
    if public and (not topic_name or not topic_update or len(topic_update) > 1000
                   or len(topic_name) > 120 or not topic_name.strip() or not topic_update.strip()):
        raise ToolError("공개 토픽 이름과 최대 1,000자의 공개 문구를 먼저 확인해 주세요.")
    lines = ["개인 지식 저널에 저장할까요? 저널은 비공개입니다.",
             f"제목 · {_field(title)}", f"요약 · {_field(description, 200)}",
             f"본문 미리보기 · {_field(content, 240)}"]
    if public:
        # A new public topic includes tags as well as its name and text. Do
        # not truncate or silently rewrite any potentially published value.
        if len(tags) > 32 or sum(map(len, tags)) > 256:
            raise ToolError("공개 토픽에 사용할 태그를 줄여 주세요.")
        public_fields = [topic_name, topic_update, *tags]
        if any(re.search(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", item)
               for item in public_fields if item):
            raise ToolError("공개 문구의 특수 제어 문자를 제거해 주세요.")
        lines.extend([f"공개 토픽 · {topic_name}", f"새 공개 토픽에 포함될 태그 · {json.dumps(tags, ensure_ascii=False)}",
                      f"공개할 문구\n{topic_update}"])
    else:
        lines.append(f"태그 · {_field(', '.join(t[:48] for t in tags[:8]), 120)}")
        if topic_name:
            lines.extend([f"비공개 토픽에도 반영 · {_field(topic_name, 120)}",
                          f"토픽 문구 · {_field(topic_update, 320)}"])
    message = "\n".join(lines)
    if len(message.encode("utf-16-le")) > 4800:
        raise ToolError("확인 폼에 공개 내용을 모두 표시할 수 있도록 내용을 줄여 주세요.")
    return Question(message, "저장 및 토픽 공개에 동의합니다" if public else "비공개로 저장합니다")


def review_question(candidate_id: str, approved: bool, note: str | None) -> Question:
    user_id = owner()
    service = create_learning_session_service()
    try:
        candidate = service.pending_candidate(user_id, candidate_id)
    except (KeyError, ValueError):
        candidate = None
    finally:
        service.repository.db_manager.close()
    if not candidate:
        raise ToolError("본인의 검토 대기 중인 후보를 찾지 못했습니다.")
    action = "승인" if approved else "거절"
    return Question("\n".join([
        f"이 학습 후보 하나를 {action}할까요? 지식 저장은 별도 작업입니다.",
        f"후보 · {candidate_id}", f"유형 · {_field(candidate['candidate_type'])}",
        f"제목 · {_field(candidate['title'])}", f"요약 · {_field(candidate['description'], 300)}",
        f"본문 미리보기 · {_field(candidate.get('preview'), 240)}",
        f"토픽 · {_field(candidate.get('topic_name'), 120)}", f"검토 메모 · {_field(note)}",
    ]), f"이 후보를 {action}합니다", candidate["content_hash"])


@dataclass(frozen=True)
class Confirmed:
    request_id: str


async def confirm(ctx: Context, question: Question) -> Confirmed | InputRequiredResult:
    """One question per invocation. The SDK unseals request_state before this handler."""
    user_id = owner()
    caps = ctx.client_capabilities
    modes = caps.elicitation if caps else None
    if (not ctx.protocol_version or not is_version_at_least(ctx.protocol_version, "2026-07-28")
            or modes is None or (modes.form is None and modes.url is not None)):
        raise ToolError("저장하지 않았습니다. Form 입력을 지원하는 MCP 2026-07-28 클라이언트와 허용 설정이 필요합니다.")
    cache: ConfirmationStore = confirmation_store()
    if ctx.request_state is None:
        if ctx.input_responses is not None:
            raise ToolError("확인 요청을 다시 시작해 주세요.")
        nonce = secrets.token_urlsafe(24)
        if not await mcp_work_pool.run(cache.issue, user_id, nonce, question.digest, TTL_SECONDS):
            raise ToolError("확인 요청이 많거나 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도해 주세요.")
        form = ElicitRequestFormParams(message=question.message, requested_schema={
            "type": "object", "properties": {"confirm": {"type": "boolean", "title": question.confirm_label}},
            "required": ["confirm"],
        })
        return InputRequiredResult(input_requests={"confirm": ElicitRequest(params=form)}, request_state=nonce)

    nonce = ctx.request_state
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", nonce) or await mcp_work_pool.run(
        cache.consume, user_id, nonce
    ) != question.digest:
        raise ToolError("확인 요청이 만료되었거나 대상이 변경되었습니다. 다시 시작해 주세요.")
    answers = ctx.input_responses or {}
    answer = answers.get("confirm")
    if (set(answers) != {"confirm"} or not isinstance(answer, ElicitResult) or answer.action != "accept"
            or not isinstance(answer.content, dict) or set(answer.content) != {"confirm"}
            or answer.content["confirm"] is not True):
        raise ToolError("확인하지 않아 변경하지 않았습니다.")
    return Confirmed("confirmation:" + nonce)
