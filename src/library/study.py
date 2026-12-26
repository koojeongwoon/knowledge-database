"""A deliberately self-assessed study client for the same sessions used by the tutor."""

from types import SimpleNamespace
from uuid import uuid4

from src.api.decorators import tool_wrapper
from src.api.handlers.knowledge import KnowledgeCommitApiHandler
from src.api.handlers.learning import LearningCandidateCommitHandler
from src.core.logging.audit import log_audit
from src.core.storage.versions import WriteConflict, content_hash
from src.learning.application.session_service import LearningSessionService
from src.learning.domain.feedback import LearningFeedbackPlanner
from src.learning.infrastructure.repository import LearningSessionRepository
from src.library.notes import checked_path
from src.library.review import inbox_item, record
from src.wiki.domain.parser import parse_markdown_content

QUESTIONS = {
    "retrieval": ("retrieval", "none", "자료를 덮고 ‘{topic}’의 핵심 결론과 적용 조건을 적어 보세요."),
    "comprehension": (
        "comparison",
        "none",
        "‘{topic}’의 원리를 처음 듣는 사람에게 설명해 보세요. 조건 하나가 빠지면 왜 결론이 달라지나요?",
    ),
    "near_transfer": (
        "application",
        "near",
        "‘{topic}’의 기존 사례에서 조건 하나만 바꾸세요. 예상 결과와 그 근거를 적어 보세요.",
    ),
    "far_transfer": (
        "application",
        "far",
        "‘{topic}’의 원리를 제약이 다른 분야에 적용해 보세요. 적용할 수 없는 경계도 설명해 보세요.",
    ),
}
RETRY = {
    "retrieval": "‘{topic}’을 한 문장으로 정의한 뒤 꼭 기억해야 할 조건을 나열해 보세요.",
    "comprehension": "‘{topic}’에 대한 흔한 오해를 한 가지 들고 왜 틀렸는지 설명해 보세요.",
    "near_transfer": "‘{topic}’이 적용되는 두 사례를 만들고 한 가지 차이가 판단에 미칠 영향을 설명해 보세요.",
    "far_transfer": "‘{topic}’을 다른 직무에 설명한다고 가정하세요. 같은 원리가 적용되는 상황과 예외를 하나씩 만드세요.",
}


def service(ws):
    return LearningSessionService(LearningSessionRepository(ws.db))


def summary(ws):
    sessions = ws.rows(
        """
        SELECT session_id,status,topic,goal,updated_at,effective_scope FROM knowledge_learning_sessions
        WHERE owner_id=%s ORDER BY status='active' DESC,updated_at DESC LIMIT 100
    """,
        (ws.owner,),
    )
    candidates = ws.rows(
        """
        SELECT candidate_id,title,status FROM knowledge_learning_knowledge_candidates WHERE owner_id=%s
        AND status IN ('pending','approved','committing') ORDER BY created_at DESC
    """,
        (ws.owner,),
    )
    diagnoses = ws.rows(
        """SELECT item_key,note,updated_at FROM knowledge_review_decisions
                           WHERE owner_id=%s AND kind='diagnosis' ORDER BY updated_at DESC LIMIT 20""",
        (ws.owner,),
    )
    due = service(ws).list_due_reviews(ws.owner, 100)["reviews"]
    for item in due:
        level = item["transfer_level"] + "_transfer"
        item["prompt"] = RETRY[level].format(topic=item["topic"])
        if item["prompt"] == item["question_contract"]["source_prompt"]:
            item["prompt"] = QUESTIONS[level][2].format(topic=item["topic"])
    return {"sessions": sessions, "due": due, "candidates": candidates, "diagnoses": diagnoses}


def diagnose(ws, topic, answer, inbox_id):
    if inbox_id:
        ws.inbox.get_item(inbox_id)
    return record(
        ws,
        "diagnosis",
        uuid4().hex,
        content_hash(answer),
        "unverified",
        topic + "\n" + answer + ("\n수집함 · " + inbox_id if inbox_id else ""),
    )


def _source(ws, path, inbox_id):
    if bool(path) == bool(inbox_id):
        raise ValueError("학습에 사용할 자료를 하나 선택하세요.")
    if path:
        if ws.one(
            """SELECT 1 FROM knowledge_library_documents WHERE owner_id=%s
                     AND file_path=%s AND archived_at IS NOT NULL""",
            (ws.owner, path),
        ):
            raise ValueError("보관한 문서를 먼저 복원하세요.")
        raw = ws.storage.read_text(checked_path(path))
        parsed = parse_markdown_content(raw)
        fm = parsed["frontmatter"]
        excerpt = "\n".join(
            str(x)
            for x in (fm.get("conclusion"), fm.get("conditions"), fm.get("exceptions"), parsed["body"])
            if x
        )
        title, scope, ref = fm.get("title") or path, "knowledge", path
    else:
        item = inbox_item(ws, inbox_id)
        excerpt = raw = item.get("content") or ""
        title, scope, ref = item["item"]["title"], "inbox", inbox_id
    if not excerpt.strip():
        raise ValueError("본문이 없어 자료 기반 학습을 시작할 수 없습니다. 자기 진단을 이용하세요.")
    return {
        "source_type": scope,
        "source_ref": ref,
        "metadata": {
            "title": str(title),
            "sha256": content_hash(raw),
            "excerpt": excerpt[:12000],
            "truncated": len(excerpt) > 12000,
            "authority": "unverified" if inbox_id else "personal",
        },
    }


def start(ws, topic, goal, level, duration, path, inbox_id, request_id):
    source = _source(ws, path, inbox_id)
    topic = (topic or source["metadata"]["title"]).strip()[:300]
    scope = source["source_type"]
    return service(ws).start(
        ws.owner,
        topic,
        scope,
        scope,
        goal,
        level,
        duration,
        QUESTIONS["retrieval"][2].format(topic=topic),
        [source],
        "web:" + request_id,
    )


def resume(ws, session_id):
    learning = service(ws)
    data = learning.resume(ws.owner, session_id)
    data["readiness"] = learning.prepare_completion(ws.owner, session_id)
    data["sources"] = [
        {k: v for k, v in s.items() if k != "metadata"}
        | {"title": (s.get("metadata") or {}).get("title") or s["source_ref"]}
        for s in data["sources"]
    ]
    return data


def evidence(ws, session_id):
    history = service(ws).resume(ws.owner, session_id)
    sources = []
    for source in history["sources"]:
        value = source.get("metadata") or {}
        if not value.get("excerpt"):
            ref = source["source_ref"]
            try:
                value = _source(
                    ws,
                    ref if source["source_type"] == "knowledge" else None,
                    ref if source["source_type"] == "inbox" else None,
                )["metadata"]
            except (ValueError, FileNotFoundError, KeyError):
                continue
        sources.append({**value, "ref": source["source_ref"], "type": source["source_type"]})
    return sources


def _refs(sources):
    return [("inbox:" if item["type"] == "inbox" else "") + item["ref"] for item in sources]


def answer(
    ws, *, session_id, question_id, review_id, answer, assessment, confidence, support, correction, request_id
):
    learning = service(ws)
    data = resume(ws, session_id)
    if review_id:
        due = ws.one(
            """SELECT transfer_level FROM knowledge_learning_reviews WHERE owner_id=%s
            AND session_id=%s AND review_id=%s AND question_id=%s AND status='scheduled' AND due_at<=now()""",
            (ws.owner, session_id, review_id, question_id),
        )
        if not due:
            raise WriteConflict("복습 기한 또는 이전 제출 내역을 확인해 주세요.")
        dimension, level = "transfer", due["transfer_level"]
    else:
        question = data["questions"][-1]
        if question["question_id"] != question_id or question["attempt_id"]:
            raise WriteConflict("이미 답한 질문입니다. 세션을 다시 열어 주세요.")
        dimension, level = question["learning_dimension"], question["transfer_level"]
    refs = _refs(evidence(ws, session_id))
    missing = [correction] if correction and assessment == "partial" else []
    errors = [correction] if correction and assessment == "misconception" else []
    plan = LearningFeedbackPlanner().plan(
        assessment,
        confidence,
        missing,
        errors,
        refs,
        learning_dimension=dimension,
        transfer_level=level,
        support_level=support,
    )
    plan["assessment_source"] = "self"
    plan["reflection"] = correction
    if review_id:
        result = learning.record_review(
            ws.owner, review_id, answer, assessment, confidence, plan, "web:" + request_id
        )
    else:
        remaining = data["readiness"]["missing_evidence"]
        current = level + "_transfer" if dimension == "transfer" else dimension
        if plan["learning_evidence"]["independent_success"] and current in remaining:
            remaining.remove(current)
        prompt, kind, transfer = None, "retrieval", "none"
        if remaining:
            target = remaining[0]
            kind, transfer, text = QUESTIONS[target]
            prompt = text.format(topic=data["session"]["topic"])
            if prompt == question["prompt"]:
                prompt = RETRY[target].format(topic=data["session"]["topic"])
        result = learning.record_attempt(
            ws.owner,
            session_id,
            question_id,
            answer,
            assessment,
            confidence,
            plan,
            missing,
            errors,
            refs,
            prompt,
            kind,
            refs,
            "web:" + request_id,
            transfer,
        )
    return {**result, "feedback": plan}


def continue_session(ws, session_id):
    """Older tutor sessions may end with an answer and no next question."""
    data = resume(ws, session_id)
    missing = data["readiness"]["missing_evidence"]
    last = data["questions"][-1]
    if data["session"]["status"] != "active" or not last["attempt_id"] or not missing:
        raise ValueError("이미 질문이 있거나 완료할 수 있는 세션입니다.")
    target = missing[0]
    kind, level, prompt = QUESTIONS[target]
    with ws.db.transaction() as cur:
        cur.execute(
            """SELECT 1 FROM knowledge_learning_sessions WHERE session_id=%s
                       AND owner_id=%s AND status='active' FOR UPDATE""",
            (session_id, ws.owner),
        )
        if not cur.fetchone():
            raise WriteConflict("세션 상태가 변경됐습니다.")
        cur.execute(
            """INSERT INTO knowledge_learning_questions(question_id,session_id,owner_id,
                       sequence_no,question_type,learning_dimension,transfer_level,prompt)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                uuid4(),
                session_id,
                ws.owner,
                last["sequence_no"] + 1,
                kind,
                "transfer" if level != "none" else target,
                level,
                prompt.format(topic=data["session"]["topic"]),
            ),
        )
    return resume(ws, session_id)


def stage(ws, session_id, title, content, description, tags, candidate_type, request_id):
    refs = _refs(evidence(ws, session_id))
    if not refs and candidate_type != "unresolved_question":
        raise ValueError("근거를 확인할 수 없습니다. 미해결 질문으로 남겨 주세요.")
    if candidate_type == "inbox_promotion" and not any(r.startswith("inbox:") for r in refs):
        raise ValueError("수집함 자료의 본문이 필요합니다.")
    return service(ws).stage_knowledge_candidates(
        ws.owner,
        session_id,
        [
            {
                "candidate_type": candidate_type,
                "title": title,
                "description": description,
                "tags": tags,
                "content": content,
                "evidence_refs": refs,
                "client_request_id": "web:" + request_id,
            }
        ],
    )


def commit(ws, candidate_id):
    @tool_wrapper
    def save(**kwargs):
        return KnowledgeCommitApiHandler(
            runtime_factory=lambda: SimpleNamespace(coordinator=ws.coordinator, close=lambda: None),
            audit=log_audit,
        ).commit(user_id=ws.owner, image_paths=None, resource_paths=None, resource_summaries=None, **kwargs)

    return LearningCandidateCommitHandler(lambda: service(ws), save).commit(ws.owner, candidate_id)
