from typing import Literal
from uuid import UUID

from fastapi import Depends, Query
from pydantic import Field

from src.library import releases
from src.settings.web_library import Digest, Path, Payload, Short, download


class Draft(Payload):
    name: str = Field(min_length=1, max_length=160)
    version: str = Field(min_length=1, max_length=80)
    purpose: str = Field(min_length=1, max_length=4000)
    paths: list[Path] = Field(min_length=1, max_length=200)
    base_release_id: UUID | None = None
    replacing: UUID | None = None


class Choice(Payload):
    confirmed: Literal[True]


class Usage(Payload):
    project: Short
    task: Short
    tests: str = Field("", max_length=4000)


class State(Choice):
    status: Literal["retired", "revoked"]


class Passage(Payload):
    path: Path
    text: str = Field(min_length=1, max_length=2_097_152)


class Selection(Payload):
    mode: Literal["original", "share"]
    destination: Short
    passages: list[Passage] = Field(default_factory=list, max_length=200)


class Export(Selection, Choice):
    proof: Digest


def add_baseline_routes(router, session):
    @router.get("/baselines")
    def listing(q: str = Query("", max_length=300), ws=Depends(session)):
        return releases.listing(ws, q)

    @router.post("/baselines/drafts")
    def prepare(payload: Draft, ws=Depends(session)):
        return releases.prepare(ws, **payload.model_dump(mode="json"))

    @router.get("/baselines/drafts/{draft_id}")
    def draft(draft_id: UUID, ws=Depends(session)):
        return releases.draft_detail(ws, draft_id)

    @router.post("/baselines/drafts/{draft_id}/reject")
    def reject(draft_id: UUID, payload: Choice, ws=Depends(session)):
        return releases.reject(ws, draft_id)

    @router.post("/baselines/drafts/{draft_id}/confirm")
    def confirm(draft_id: UUID, payload: Choice, ws=Depends(session)):
        return releases.service(ws).confirm(str(draft_id))

    @router.get("/baselines/{release_id}")
    def detail(release_id: UUID, ws=Depends(session)):
        return releases.detail(ws, release_id)

    @router.post("/baselines/{release_id}/status")
    def change(release_id: UUID, payload: State, ws=Depends(session)):
        return releases.change_status(ws, release_id, payload.status)

    @router.post("/baselines/{release_id}/use")
    def record(release_id: UUID, payload: Usage, ws=Depends(session)):
        return releases.use(ws, release_id, **payload.model_dump())

    @router.get("/baselines/{release_id}/search")
    def search(release_id: UUID, q: str = Query(min_length=1, max_length=300), ws=Depends(session)):
        return releases.search(ws, str(release_id), q)

    @router.post("/baselines/{release_id}/preview")
    def preview(release_id: UUID, payload: Selection, ws=Depends(session)):
        return releases.package(ws, release_id, **payload.model_dump())[0]

    @router.post("/baselines/{release_id}/export")
    def export(release_id: UUID, payload: Export, ws=Depends(session)):
        data = releases.export(ws, release_id, **payload.model_dump(exclude={"confirmed"}))
        return download(f"baseline-{release_id}.zip", data)
