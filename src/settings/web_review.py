from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import Depends, Query
from pydantic import Field

from src.library import notes, review, study
from src.settings.web_library import Digest, NewNote, Path, Payload, Short


class InboxReview(Payload):
    item_id: str
    fingerprint: Digest
    decision: Literal["reviewed", "hold", "dismiss", "pending"]
    note: str = Field("", max_length=2000)


class InboxPromotion(NewNote):
    inbox_id: str
    inbox_sha256: Digest


class TextSource(Payload):
    title: Short
    content: str = Field(min_length=1, max_length=2_097_152)
    original_url: str | None = Field(None, max_length=2048)
    note: str = Field("", max_length=2000)


class Pair(Payload):
    older: Path
    newer: Path
    fingerprint: Digest
    decision: Literal["append", "replace", "keep", "hold", "reject"]
    note: str = Field("", max_length=2000)


class Expiry(Payload):
    path: Path
    expected: Digest
    decision: Literal["reviewed", "hold", "dismiss"]
    expires_on: date | None = None
    note: str = Field("", max_length=2000)
    confirm_public: bool = False


class Diagnosis(Payload):
    topic: Short
    answer: str = Field(min_length=1, max_length=20000)
    inbox_id: str | None = None


class Request(Payload):
    request_id: str = Field(min_length=1, max_length=80)


class StudyStart(Request):
    topic: str = Field("", max_length=300)
    level: Literal["beginner", "practical", "advanced"] = "practical"
    goal: str = Field("스스로 설명하고 적용하기", max_length=500)
    duration: int = Field(20, ge=5, le=120)
    path: Path | None = None
    inbox_id: str | None = None


class StudyAnswer(Request):
    question_id: UUID
    review_id: UUID | None = None
    answer: str = Field(min_length=1, max_length=20000)
    assessment: Literal["mastered", "partial", "misconception", "unknown", "unverifiable"]
    support: Literal["none", "light", "substantial"]
    confidence: Literal["low", "medium", "high"]
    correction: str = Field("", max_length=2000)


class Candidate(Request):
    candidate_type: Literal[
        "learning_record", "knowledge_correction", "inbox_promotion", "unresolved_question"
    ]
    title: Short
    content: str = Field(min_length=1, max_length=30000)
    description: str = Field(min_length=1, max_length=2000)
    tags: list[Short] = Field(default_factory=list, max_length=20)


class Decision(Payload):
    approved: bool = Field(strict=True)
    note: str = Field("", max_length=2000)


class Completion(Payload):
    summary: str = Field("", max_length=4000)


def add_review_routes(router, session):
    @router.get("/inbox")
    def inbox(q: str = Query("", max_length=300), ws=Depends(session)):
        return review.inbox_list(ws, q)

    @router.get("/inbox/{item_id}")
    def item(item_id: str, ws=Depends(session)):
        return review.inbox_item(ws, item_id)

    @router.post("/inbox/text")
    def text(payload: TextSource, ws=Depends(session)):
        return ws.inbox.add_markdown(
            **payload.model_dump(), source_kind="external_link" if payload.original_url else "user_text"
        )

    @router.post("/inbox/review")
    def review_item(payload: InboxReview, ws=Depends(session)):
        return review.review_inbox(ws, **payload.model_dump())

    @router.post("/inbox/promote")
    def promote(payload: InboxPromotion, ws=Depends(session)):
        if payload.topic_name or payload.topic_update_text:
            raise ValueError("수집함 자료는 검토한 저널로만 저장할 수 있습니다.")
        return review.promote(ws, payload.model_dump(mode="json"))

    @router.get("/review")
    def pending(ws=Depends(session)):
        return review.overview(ws)

    @router.post("/review/pair")
    def pair(payload: Pair, ws=Depends(session)):
        return review.resolve_pair(ws, **payload.model_dump())

    @router.post("/review/expiry")
    def expiry(payload: Expiry, ws=Depends(session)):
        notes.verify(ws.storage.read_text(notes.checked_path(payload.path)), payload.expected)
        if payload.decision == "reviewed":
            if payload.expires_on and payload.expires_on <= date.today():
                raise ValueError("새 검토 기한은 오늘 이후로 정하세요.")
            notes.edit(
                ws,
                payload.path,
                payload.expected,
                {
                    "reviewed_on": date.today().isoformat(),
                    "expires_on": payload.expires_on.isoformat() if payload.expires_on else None,
                },
                reason="검토 기한 갱신",
                confirm_public=payload.confirm_public,
            )
        return review.record(ws, "expiry", payload.path, payload.expected, payload.decision, payload.note)

    @router.get("/study")
    def summary(ws=Depends(session)):
        return study.summary(ws)

    @router.post("/study/diagnose")
    def diagnose(payload: Diagnosis, ws=Depends(session)):
        return study.diagnose(ws, **payload.model_dump())

    @router.post("/study/start")
    def start(payload: StudyStart, ws=Depends(session)):
        return study.start(ws, **payload.model_dump())

    @router.get("/study/{session_id}")
    def resume(session_id: UUID, ws=Depends(session)):
        return study.resume(ws, str(session_id))

    @router.post("/study/{session_id}/continue")
    def more(session_id: UUID, ws=Depends(session)):
        return study.continue_session(ws, str(session_id))

    @router.get("/study/{session_id}/evidence")
    def evidence(session_id: UUID, ws=Depends(session)):
        return study.evidence(ws, str(session_id))

    @router.post("/study/{session_id}/answer")
    def answer(session_id: UUID, payload: StudyAnswer, ws=Depends(session)):
        return study.answer(ws, session_id=str(session_id), **payload.model_dump(mode="json"))

    @router.post("/study/{session_id}/complete")
    def complete(session_id: UUID, payload: Completion, ws=Depends(session)):
        return study.service(ws).complete(ws.owner, str(session_id), payload.summary)

    @router.post("/study/{session_id}/stage")
    def stage(session_id: UUID, payload: Candidate, ws=Depends(session)):
        return study.stage(ws, session_id=str(session_id), **payload.model_dump())

    @router.post("/candidate/{candidate_id}/review")
    def decide(candidate_id: UUID, payload: Decision, ws=Depends(session)):
        return study.service(ws).review_knowledge_candidate(
            ws.owner, str(candidate_id), **payload.model_dump()
        )

    @router.post("/candidate/{candidate_id}/commit")
    def commit(candidate_id: UUID, ws=Depends(session)):
        return study.commit(ws, str(candidate_id))
