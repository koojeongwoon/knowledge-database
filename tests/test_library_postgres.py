"""Run only on an explicitly supplied disposable PostgreSQL + pg_search database."""

import fnmatch
import os
from pathlib import PurePosixPath
from unittest.mock import MagicMock, patch
from uuid import uuid4

import psycopg
import pytest
from pgvector.psycopg import register_vector
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api.decorators import tool_wrapper
from src.api.handlers.indexing import IndexingRetryApiHandler
from src.baselines.search import BaselineSearcher
from src.baselines.service import BaselineRepository, BaselineService
from src.core.config import EMBEDDING_DIM, current_user_config
from src.core.database.connection import PostgresDatabaseManager
from src.core.database.migrations import run_database_migrations
from src.core.storage.versions import WriteConflict
from src.indexing.composition import create_wiki_indexer
from src.indexing.domain.embedding import BaseEmbeddingService
from src.indexing.domain.execution import active_claim
from src.indexing.domain.expansion import NoOpDocumentExpander
from src.indexing.infrastructure.job_repository import IndexingJobRepository
from src.library.workspace import Workspace
from src.retrieval.composition import create_wiki_searcher
from src.settings.web_library import create_library_router
from src.wiki.application.integration import (
    KnowledgeCommitCoordinator,
    WikiIntegrationManager,
)
from src.wiki.library_repository import LibraryWriter
from tests.test_knowledge_commit_integration import NOW, MemoryStorage, TopicRepository

URL = os.environ.get("KNOWLEDGE_WORKSPACE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable database")


class Database(PostgresDatabaseManager):
    schema = ""

    def connect(self):
        if self.conn is None:
            self.conn = psycopg.connect(URL, autocommit=True)
            self.conn.execute(f"SET search_path TO {self.schema}, public")
            register_vector(self.conn)


@pytest.fixture(scope="module")
def database():
    schema = "workspace_" + uuid4().hex
    Database.schema = schema
    with psycopg.connect(URL, autocommit=True) as con:
        con.execute("CREATE EXTENSION IF NOT EXISTS vector")
        con.execute("CREATE EXTENSION IF NOT EXISTS pg_search CASCADE")
        con.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        con.execute(f"CREATE SCHEMA {schema}")
        try:
            db = Database()
            run_database_migrations(db)
            yield db
        finally:
            db.close()
            con.execute(f"DROP SCHEMA {schema} CASCADE")


class Embeddings(BaseEmbeddingService):
    fail = False

    def get_dimension(self):
        return EMBEDDING_DIM

    def embed_text(self, text):
        if self.fail and "임시실패" in text:
            raise RuntimeError("temporary error")
        return ([0.0, 1.0] if text == "망원경" else [1.0, 0.0]) + [0.0] * (EMBEDDING_DIM - 2)


class Storage(MemoryStorage):
    def read_text(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        value = self.files[path]
        return value.decode() if isinstance(value, bytes) else value

    def read_bytes(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        value = self.files[path]
        return value if isinstance(value, bytes) else value.encode()

    def write_bytes(self, path, value, content_type=None):
        self.files[path] = value

    def list_files(self, target, pattern="*.md"):
        return sorted(
            path
            for path in self.files
            if path.startswith(target + "/") and fnmatch.fnmatch(PurePosixPath(path).name, pattern)
        )

    def delete_file(self, path):
        for name in list(self.files):
            if name == path or name.startswith(path + "/"):
                del self.files[name]


class Library:
    def __init__(self, db):
        self.db = db
        self.storage = Storage()
        self.owner = "u-" + uuid4().hex
        self.queue = IndexingJobRepository(db)
        self.writer = LibraryWriter(self.owner, db, self.storage)
        self.commit = KnowledgeCommitCoordinator(
            WikiIntegrationManager(self.storage, TopicRepository(), lambda: NOW, self.writer),
            self.queue,
        ).commit
        self.emb = Embeddings()
        self.settings = MagicMock()
        self.settings.get_storage_runtime_config.return_value = {}
        with (
            patch("src.indexing.composition.StorageManager", return_value=self.storage),
            patch("src.indexing.composition.create_document_expander", return_value=NoOpDocumentExpander()),
            patch("src.indexing.composition.DatabaseManager", Database),
        ):
            self.indexer = create_wiki_indexer(db, self.emb, observer=MagicMock())
        self.handler = IndexingRetryApiHandler(
            Database,
            IndexingJobRepository,
            lambda: self.settings,
            tool_wrapper(self.indexer.run_indexing),
            current_user_config,
        )

    def rows(self, query, params=()):
        with self.db.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall()


@pytest.fixture
def library(database):
    lib = Library(database)
    token = current_user_config.set({"user_id": lib.owner})
    try:
        yield lib
    finally:
        current_user_config.reset(token)
        with lib.db.cursor() as cur:
            cur.execute("DELETE FROM knowledge_indexing_jobs WHERE owner_id=%s", (lib.owner,))


@pytest.mark.parametrize("n", [10, 11, 12, 100])
def test_worker_propagates_owner_and_retries_only_failures(library, n):
    lib = library
    lib.emb.fail = n == 12
    paths = [f"qa/{i}.md" for i in range(n)]
    for i, p in enumerate(paths):
        lib.storage.write_text(p, "임시실패" if i == 0 else f"문서 {i}")
    lib.queue.enqueue(paths)
    result = lib.handler.retry(100, False)
    failed = int(lib.emb.fail)
    assert result["processed"] == n - failed
    assert len(lib.queue.list_jobs()) == failed
    if failed:
        assert result["status"] == "partial_failure"
        assert lib.queue.list_jobs()[0]["file_path"] == paths[0]
        lib.emb.fail = False
        assert lib.handler.retry(100, True)["processed"] == 1
    assert lib.rows(
        "SELECT count(distinct file_path) FROM knowledge_documents WHERE owner_id=%s", (lib.owner,)
    ) == [(n,)]
    assert not lib.rows("SELECT 1 FROM knowledge_documents WHERE owner_id='SYSTEM'")
    assert not lib.queue.list_jobs()


def test_worker_cannot_acknowledge_or_replace_a_newer_write(library):
    lib = library
    paths = ["qa/test.md"]
    lib.queue.enqueue(paths)
    old = lib.queue.claim(owner_id=lib.owner)[0]["claim_token"]
    lib.storage.write_text(paths[0], "두 번째")
    lib.queue.enqueue(paths)
    assert lib.queue.complete(paths, lib.owner, old) == 0
    lib.queue.fail(paths, "stale", lib.owner, old)
    assert lib.queue.list_jobs()[0]["status"] == "pending"
    assert lib.handler.retry(10, False)["processed"] == 1
    token = active_claim.set(old)
    try:
        lib.storage.write_text(paths[0], "첫 번째")
        with pytest.raises(Exception, match="최근의 색인"):
            lib.indexer.run_indexing(paths)
    finally:
        active_claim.reset(token)
    assert lib.rows("SELECT content FROM knowledge_documents WHERE owner_id=%s", (lib.owner,)) == [
        ("두 번째",)
    ]


def test_visibility_isolation_and_request_ids(library):
    lib = library
    args = dict(
        title="메모",
        description="메모",
        tags=["태그"],
        content="비공개일지",
        topic_name="payments",
        topic_update_text="비공개토픽",
    )
    saved = lib.commit(**args, client_request_id="same")
    replay = lib.commit(**args, client_request_id="same")
    assert replay["qa_file_path"] == saved["qa_file_path"] and replay["idempotent_replay"]
    with pytest.raises(WriteConflict):
        lib.commit(**{**args, "content": "다른 내용"}, client_request_id="same")
    assert len(lib.storage.files) == 2
    lib.commit(
        title="공용",
        description="",
        tags=[],
        content="개인",
        topic_name="public-sample",
        topic_update_text="공개토픽",
        visibility="public",
    )
    assert lib.handler.retry(100, False)["processed"] == 4
    other = current_user_config.set({"user_id": "other"})
    try:
        searcher = create_wiki_searcher(lib.db, lib.emb)
        found = searcher.search("비공개토픽")
        assert [f["file_path"] for f in found] == ["topics/Development/public-sample.md"]
        assert "비공개" not in str(found)
    finally:
        current_user_config.reset(other)


@pytest.fixture
def client(library):
    async def auth(header, session):
        if not header:
            raise HTTPException(401)
        return header

    def factory(owner):
        storage = library.storage if owner == library.owner else Storage()
        return Workspace(owner, Database(), {}, storage=storage, embeddings=library.emb)

    app = FastAPI()
    app.include_router(create_library_router(auth, factory))
    with TestClient(
        app, base_url="http://testserver/api/library/", headers={"Authorization": library.owner}
    ) as c:
        yield c


def test_catalog_private_history_search_audit_and_archive(library, client):
    c = client
    payload = {
        "title": "구매 승인",
        "body": "## 예외\n할인 결제에는 예외가 있다.",
        "tags": ["정책"],
        "aliases": ["거래"],
        "request_id": "c1",
    }
    saved = c.post("note", json=payload)
    assert saved.status_code == 201, saved.text
    path = saved.json()["path"]
    assert c.post("note", json=payload).json()["path"] == path
    assert c.post("note", json={**payload, "title": "충돌"}).status_code == 409
    assert c.post("note", json={**payload, "owner": "bad"}).status_code == 422
    for q in ("구매", "예외", "할인 결제", "정책", "거래", path, "qa/"):
        response = c.get("search", params={"q": q})
        assert response.status_code == 200, response.text
        result = response.json()
        assert (
            result["total"] == 1 and result["search_id"] and result["items"][0]["index_status"] == "pending"
        )
    assert c.get("search", params={"q": "%"}).json()["total"] == 0
    assert library.handler.retry(20, False)["processed"] == 1
    assert c.get("search", params={"q": "할인", "semantic": True}).json()["warning"] is None
    doc = c.get("note", params={"path": path}).json()
    assert doc["visibility"] == "private" and doc["index_status"] == "ready"
    assert c.get("home").json()["recent"][0]["path"] == path
    other = {"Authorization": "visitor"}
    assert not c.get("search", headers=other).json()["total"]
    assert not c.get("search", params={"q": "정책", "semantic": True}, headers=other).json()["total"]
    assert c.get("note", params={"path": path}, headers=other).status_code == 404
    assert c.get("note", params={"path": "qa/../topics/b.md"}).status_code == 422
    revision = {"path": path, "expected": doc["content_hash"]}
    assert c.put("note", json={**revision, "visibility": "public", "confirm_public": True}).status_code == 422
    edited = c.put("note", json={**revision, "body": "개정된 본문", "conclusion": "기한 만료"}).json()
    assert edited["content_hash"] != revision["expected"]
    assert c.put("note", json={**revision, "body": "갱신"}).status_code == 409
    version_id = doc["versions"][0]["id"]
    diff = c.get("compare", params={"path": path, "version_id": version_id}).json()["diff"]
    assert "+개정된 본문" in diff
    assert c.get("compare", params={"path": path, "version_id": version_id}, headers=other).status_code == 404
    restored = c.post(
        "restore", json={**revision, "expected": edited["content_hash"], "version_id": version_id}
    )
    assert restored.json()["content_hash"] == revision["expected"]
    assert c.post("archive", json={**revision, "archived": True}).is_success
    assert not c.get("search").json()["items"]
    assert not create_wiki_searcher(library.db, library.emb, owner_only=True).search("구매")
    assert c.get("search", params={"scope": "archive"}).json()["total"] == 1
    assert c.put("note", json={**revision, "body": "보관한 문서 편집"}).status_code == 409
    assert c.post("archive", json={**revision, "archived": False}).is_success
    assert c.get("search").json()["total"] == 1


def test_explicit_shared_document_and_scoped_search(library, client):
    path = "topics/rule.md"
    library.storage.write_text(path, "---\ntitle: 결제\nvisibility: public\n---\n요청\n## 상세\n공유규칙")
    library.indexer.run_indexing([path])
    other = {"Authorization": "catalog-other"}
    params = {"q": "공유규칙", "scope": "shared"}
    found = client.get("search", headers=other, params=params).json()["items"][0]
    detail = client.get(f"shared/{found['shared_id']}", headers=other).json()
    assert detail["read_only"] and "공유규칙" in detail["body"]
    assert not client.get("search", headers=other, params={"q": "공유규칙", "semantic": True}).json()["items"]
    rev = {"path": path, "expected": detail["content_hash"]}
    assert client.put("note", json={**rev, "body": "수정"}).status_code == 422
    assert client.put("note", json={**rev, "visibility": "private"}).is_success
    assert client.get(f"shared/{found['shared_id']}", headers=other).status_code == 404


def test_partial_read_error_preserves_index_and_retries_only_failed_file(library):
    lib = library
    lib.storage.files = {"qa/a.md": "원문", "qa/b.md": "이전"}
    paths = list(lib.storage.files)
    lib.indexer.run_indexing(paths)
    lib.storage.files["qa/b.md"] = "수정"
    lib.queue.enqueue(paths)

    def available(path):
        if path == "qa/a.md":
            raise ConnectionError("503")
        return True

    with patch.object(lib.storage, "exists", side_effect=available):
        lib.handler.retry(20, False)
    assert [job["file_path"] for job in lib.queue.list_jobs()] == ["qa/a.md"]
    assert lib.rows(
        "SELECT content FROM knowledge_documents WHERE owner_id=%s ORDER BY file_path", (lib.owner,)
    ) == [("원문",), ("수정",)]
    assert lib.handler.retry(10, True)["processed"] == 1
    with patch.object(lib.storage, "list_files", return_value=[]):
        result = lib.indexer.run_indexing()
    assert result["deleted"] == 0 and sorted(result["failed_paths"]) == paths


def test_release_exact_copy_search_and_no_evidence(library):
    lib = library
    path = "qa/payment.md"
    source = "# 결제\n고유키\n## 상세\n승인취소 기준"
    lib.storage.files[path] = source
    lib.indexer.run_indexing([path])
    service = BaselineService(lib.owner, lib.storage, BaselineRepository(lib.db))
    draft = service.prepare(name="payment", version="v1", purpose="계약", source_paths=[path])
    write = lib.storage.write_text

    def change_after_read(target, text):
        if target.startswith("baselines/"):
            lib.storage.files[path] = "변경된 원문"
        write(target, text)

    with patch.object(lib.storage, "write_text", side_effect=change_after_read):
        release = service.confirm(draft["draft_id"])
    assert lib.storage.files[release["documents"][0]["snapshot_path"]] == source
    searcher = BaselineSearcher(lib.db, lib.emb, lib.owner)
    found = searcher.search("승인취소", release["release_id"])
    assert found[0]["sha256"] == release["documents"][0]["sha256"]
    assert found[0]["manifest_sha256"] == release["manifest_sha256"]
    assert "승인취소" in found[0]["content"]
    assert not searcher.search("망원경", release["release_id"])
    with pytest.raises(ValueError):
        BaselineSearcher(lib.db, lib.emb, "other").search("승인취소", release["release_id"])


def post(client, endpoint, **payload):
    result = client.post(endpoint, json=payload)
    assert result.is_success, (endpoint, result.text)
    return result.json()


def test_links_cannot_become_evidence_and_text_requires_review(library, client):
    lib, c = library, client
    ws = Workspace(lib.owner, lib.db, {}, storage=lib.storage)
    link = ws.inbox.add_link("https://example.org", "제목")
    detail = c.get("inbox/" + link["id"]).json()
    assert detail["content_status"] == "metadata_only"
    assert (
        c.post(
            "inbox/review",
            json={"item_id": link["id"], "fingerprint": detail["fingerprint"], "decision": "reviewed"},
        ).status_code
        == 422
    )
    assert c.post("study/start", json={"request_id": "q", "inbox_id": link["id"]}).status_code == 422
    post(c, "study/diagnose", topic="이해도", inbox_id=link["id"], answer="아직 모른다")
    assert len(c.get("study").json()["diagnoses"]) == 1
    source = post(c, "inbox/text", title="가이드", content="지난 실험", original_url=link["url"])
    assert c.get("inbox?q=가이드").json()["items"][0]["id"] == source["id"]
    original = c.get("inbox/" + source["id"]).json()
    payload = {
        "title": "내가 확인한 결과",
        "body": "실험 정리",
        "request_id": "test",
        "inbox_id": source["id"],
        "inbox_sha256": original["fingerprint"],
    }
    assert c.post("inbox/promote", json=payload).status_code == 422
    post(c, "inbox/review", decision="reviewed", item_id=source["id"], fingerprint=original["fingerprint"])
    promoted = post(c, "inbox/promote", **payload)
    assert post(c, "inbox/promote", **payload)["path"] == promoted["path"]
    lib.storage.write_text(source["storage_path"], "다른 자료")
    assert c.post("inbox/promote", json=payload).status_code == 409
    assert c.get("inbox/" + source["id"]).json()["review"] is None
    assert c.get("note", params={"path": promoted["path"]}).json()["metadata"]["inbox_id"] == source["id"]


def test_review_same_title_and_due_decision_are_reversible(library, client):
    c = client
    a = post(c, "note", title="정책", body="이전", request_id="a", expires_on="2020-01-01")
    b = post(c, "note", title="정책", body="현재", request_id="b")
    review = c.get("review").json()
    stats = c.get("home").json()["stats"]
    assert stats["pairs"] == len(review["pairs"]) == 1
    assert stats["expired"] == len(review["expired"]) == 1
    case = review["pairs"][0]
    deadline = review["expired"][0]
    post(c, "review/expiry", path=a["path"], expected=deadline["hash"], decision="reviewed")
    review = c.get("review").json()
    assert not review["expired"]
    payload = dict(older=a["path"], newer=b["path"], fingerprint=case["fingerprint"], decision="replace")
    assert c.post("review/pair", json=payload).status_code == 409
    payload["fingerprint"] = review["pairs"][0]["fingerprint"]
    post(c, "review/pair", **payload)
    assert not c.get("review").json()["pairs"]
    assert c.get("search?scope=archive").json()["items"][0]["path"] == a["path"]
    assert "이전" in library.storage.files[a["path"]]


def test_web_learning_all_dimensions_delayed_review_and_candidate_retry(library, client):
    c = client
    path = post(c, "note", title="주문 승인", body="추가 근거", request_id="x")["path"]
    first = post(c, "study/start", path=path, request_id="study")
    session = "study/" + first["session_id"]
    data = c.get(session).json()
    assert "추가 근거" not in str(data)
    assert "추가 근거" in c.get(session + "/evidence").text
    assert not post(c, session + "/complete")["completed"]
    for i, (dimension, level) in enumerate(
        [
            ("retrieval", "none"),
            ("retrieval", "none"),
            ("comprehension", "none"),
            ("transfer", "near"),
            ("transfer", "far"),
        ]
    ):
        question = c.get(session).json()["questions"][-1]
        assert (question["learning_dimension"], question["transfer_level"]) == (dimension, level)
        answer = post(
            c,
            session + "/answer",
            question_id=question["question_id"],
            answer="확인한 답변",
            request_id=f"a{i}",
            confidence="high",
            support="light" if i == 0 else "none",
            assessment="mastered",
        )
        assert answer["feedback"]["assessment_source"] == "self"
        assert answer["feedback"]["learning_evidence"]["independent_success"] == (i > 0)
    assert post(c, session + "/complete", summary="정리")["completed"]
    assert c.get(session, headers={"Authorization": "another"}).status_code == 404
    with library.db.cursor() as cur:
        cur.execute("UPDATE knowledge_learning_reviews SET due_at=now() WHERE owner_id=%s", (library.owner,))
    due = c.get("study").json()["due"][0]
    r = post(
        c,
        session + "/answer",
        question_id=due["question_id"],
        review_id=due["review_id"],
        answer="새 사례",
        request_id="r",
        confidence="low",
        support="none",
        assessment="mastered",
    )
    assert r["next_transfer_level"] == "far"
    assert len(c.get("study").json()["due"]) == 4
    for i, approve in enumerate([False, True]):
        staged = post(
            c,
            session + "/stage",
            candidate_type="learning_record",
            title="결론",
            content="주문 규칙",
            description="정리",
            request_id="stage" + str(i),
        )
        candidate = "candidate/" + staged["candidates"][0]["candidate_id"]
        assert c.post(candidate + "/commit").status_code == 422
        post(c, candidate + "/review", approved=approve)
        if not approve:
            assert c.post(candidate + "/commit").status_code == 422
            assert list(library.storage.files) == [path]
            continue
        with (
            patch("src.library.study.log_audit"),
            patch(
                "src.learning.infrastructure.repository.LearningSessionRepository.mark_knowledge_candidate_committed",
                side_effect=ConnectionError("temporary"),
            ),
        ):
            assert c.post(candidate + "/commit").status_code == 503
        with patch("src.library.study.log_audit"):
            receipt = post(c, candidate + "/commit")
            assert post(c, candidate + "/commit")["idempotent_replay"]
        assert len(library.storage.files) == 2
        saved = library.storage.files[receipt["candidate"]["qa_file_path"]]
        assert path in saved and first["session_id"] in saved
    from src.learning.infrastructure.dashboard_repository import (
        LearningDashboardRepository,
    )

    metrics = LearningDashboardRepository(library.db).metrics(library.owner, 30)
    assert metrics["self_assessments"]["mastered"] == 5 and metrics["client_llm_assessments"]["mastered"] == 0


def test_baseline_workflow_refresh_diffs_exports_and_status(library, client):
    from io import BytesIO
    from zipfile import ZipFile

    c = client
    path = post(c, "note", title="개인기록", body="첫 번째 규칙", request_id="note")["path"]
    library.handler.retry(10, False)
    params = dict(name="규정", version="v1", purpose="계약 승인", paths=[path])
    draft = post(c, "baselines/drafts", **params)
    draft_url = "baselines/drafts/" + draft["draft_id"]
    assert c.get(draft_url).json()["ready"]
    assert c.post("baselines/drafts", json=params).status_code == 422
    old = draft["sources"][0]["sha256"]
    assert c.put(
        "note", json={"path": path, "expected": old, "body": "공유 가능 문장\n개인만 볼 내용"}
    ).is_success
    assert c.post(draft_url + "/confirm", json={"confirmed": True}).status_code == 422
    stale = c.get(draft_url).json()
    assert not stale["ready"] and "-첫 번째 규칙" in stale["documents"][0]["diff"]
    updated = post(c, "baselines/drafts", **params, replacing=draft["draft_id"])
    assert c.get(draft_url).status_code == 404
    library.handler.retry(10, False)
    draft_url = "baselines/drafts/" + updated["draft_id"]
    assert c.post(draft_url + "/confirm", json={}).status_code == 422
    release = post(c, draft_url + "/confirm", confirmed=True)
    rid = release["release_id"]
    base = "baselines/" + rid
    assert c.get(base, headers={"Authorization": "other"}).status_code == 404
    assert c.get("baselines?q=승인").json()["releases"][0]["release_id"] == rid
    assert c.get(base).json()["verified"]
    assert c.get(base + "/search?q=망원경").json()["status"] == "no_evidence"
    with patch.object(library.emb, "embed_text", side_effect=ConnectionError("offline")):
        degraded = c.get(base + "/search?q=가능").json()
        assert degraded["status"] == "matched" and degraded["matches"][0]["release_id"] == rid
        assert "단어" in degraded["warning"]
        missing = c.get(base + "/search?q=망원경").json()
        assert missing["matches"] == [] and missing["status"] == "no_evidence"
        assert c.get("search?q=가능&semantic=true").json()["warning"]
    post(c, base + "/use", project="주문", task="승인", tests="중복 결제")
    assert c.get("note", params={"path": path}).json()["baselines"][0]["uses"][0]["task"] == "승인"
    selection = {
        "mode": "share",
        "destination": "검토자",
        "passages": [{"path": path, "text": "공유 가능 문장"}],
    }
    preview = post(c, base + "/preview", **selection)
    assert path not in str(preview) and "개인" not in str(preview)
    selection.update(proof=preview["proof"], confirmed=True)
    assert c.post(base + "/export", json={**selection, "destination": "다른 사람"}).status_code == 409
    zipped = c.post(base + "/export", json=selection)
    assert zipped.status_code == 200, zipped.text
    with ZipFile(BytesIO(zipped.content)) as bundle:
        assert bundle.read("passages/001.md").decode() == "공유 가능 문장\n"
        assert len(bundle.filelist) == 2
    stored = {"mode": "original", "destination": "내 보관함"}
    original = post(c, base + "/preview", **stored)
    assert "baselines/규정/v1/baseline.yaml" in original["files"]
    assert c.put(
        "note", json={"path": path, "expected": release["documents"][0]["sha256"], "body": "바뀐 원본"}
    ).is_success
    assert post(c, base + "/preview", **stored) == original
    assert c.get(base).json()["documents"][0]["diff"]
    assert c.get("home").json()["stats"]["changed"] == 1
    assert c.get("review").json()["changed"][0]["release_id"] == rid
    params.update(version="v2", base_release_id=rid)
    second = post(c, "baselines/drafts", **params)
    v2 = "baselines/drafts/" + second["draft_id"]
    assert c.get(v2).json()["comparison"]["files"][0]["diff"]
    post(c, v2 + "/reject", confirmed=True)
    assert post(c, "baselines/drafts", **params)["version"] == "v2"
    post(c, base + "/status", status="retired", confirmed=True)
    assert c.get(base + "/search?q=검색").status_code == 409
    assert post(c, base + "/preview", **stored) == original
    assert c.post(base + "/export", json=selection).status_code == 409
    post(c, base + "/status", status="revoked", confirmed=True)
    assert c.post(base + "/preview", json=stored).status_code == 409


def test_corrupt_destination_or_chunk_cannot_be_confirmed(library):
    lib = library
    path = "qa/quote.md"
    lib.storage.files[path] = "확인한 원문"
    lib.indexer.run_indexing([path])
    service = BaselineService(lib.owner, lib.storage, BaselineRepository(lib.db))
    draft = service.prepare(name="규칙", version="v1", purpose="검증", source_paths=[path])
    write = lib.storage.write_text

    def corrupt(target, text):
        write(target, "오류" if target.startswith("baselines/") else text)

    with (
        patch.object(lib.storage, "write_text", side_effect=corrupt),
        pytest.raises(ValueError, match="저장 결과"),
    ):
        service.confirm(draft["draft_id"])
    assert not any(k.startswith("baselines/") for k in lib.storage.files)
    with lib.db.cursor() as cur:
        cur.execute("UPDATE knowledge_documents SET content='오류' WHERE owner_id=%s", (lib.owner,))
    with pytest.raises(ValueError, match="일치하는 인덱스"):
        service.confirm(draft["draft_id"])


def test_backup_check_before_missing_only_recovery_with_assets(library, client):
    from io import BytesIO
    from zipfile import ZipFile

    c = client
    path = post(c, "note", title="그림", body="![[assets/graph.png]]", request_id="capture")["path"]
    asset = path.rsplit("/", 1)[0] + "/assets/graph.png"
    library.storage.write_bytes(asset, b"\x89PNG")
    assert c.get("asset", params={"path": path, "name": "graph.png", "preview": True}).content == b"\x89PNG"
    assert c.get("asset", params={"path": path, "name": "../not-allowed"}).status_code == 404
    assert c.get("status").json()["stats"]["total"] == 1
    report = c.get("inspect").json()
    assert report["counts"] == {"unindexed": 1}
    assert len(library.storage.files) == 2
    data = c.get("backup")
    assert data.status_code == 200, data.text
    files = {"file": ("backup.zip", data.content, "application/zip")}
    check = c.post("backup/check", files=files)
    assert check.status_code == 200, check.text
    assert check.json()["valid"] and all(r["status"] == "same" for r in check.json()["records"])
    assert c.post("backup/check", files=files, headers={"Authorization": "other"}).status_code == 422
    form = {"proof": check.json()["proof"], "paths": path}
    assert c.post("backup/restore", files=files, data=form).status_code == 409
    tampered = BytesIO()
    with ZipFile(BytesIO(data.content)) as source, ZipFile(tampered, "w") as dest:
        assert "history/learning_reviews.jsonl" in source.namelist()
        assert not any("settings" in n or "api_keys" in n for n in source.namelist())
        for name in source.namelist():
            if name != "objects/" + asset:
                dest.writestr(name, b"tampered" if name == "objects/" + path else source.read(name))
    bad = {"file": ("broken.zip", tampered.getvalue())}
    result = c.post("backup/check", files=bad).json()
    assert (
        not result["valid"]
        and result["damaged"] == ["objects/" + path]
        and result["missing"] == ["objects/" + asset]
    )
    assert c.post("backup/restore", files=bad, data=form).status_code == 409
    library.storage.delete_file(path)
    library.storage.delete_file(asset)
    check = c.post("backup/check", files=files).json()
    assert [r["path"] for r in check["records"] if r.get("restorable")] == [path]
    recovered = c.post("backup/restore", files=files, data=form)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json() == {"restored": [path], "assets": [asset]}
    assert library.storage.read_bytes(asset) == b"\x89PNG"


def test_inspect_existing_data_only_and_queue_explicit_paths(library, client):
    paths = ["topics/old.md", "topics/pub.md", "qa/other.md"]
    library.storage.files = {
        paths[0]: "private",
        paths[1]: "---\nvisibility: public\n---\nshared",
        paths[2]: "entry",
    }
    c = client
    page1 = c.get("inspect?limit=2").json()
    assert page1["total"] == 3 and len(page1["rows"]) == 2
    page2 = c.get("inspect", params={"limit": 2, "after": page1["next"]}).json()
    assert len(page2["rows"]) == 1 and page2["counts"]["public_review"] == 1
    assert c.get("home").json()["stats"]["documents"] == 0
    post(c, "reindex", paths=[paths[0]])
    assert c.get("home").json()["stats"]["documents"] == 1
    assert c.get("status").json()["jobs"][0]["file_path"] == paths[0]


def test_preview_does_not_mark_read_and_edit_preserves_heading_and_history(library, client):
    path = post(client, "note", title="원래 제목", body="## 주제\n\ndata", request_id="heading")["path"]
    preview = client.get("note", params={"preview": True, "path": path}).json()
    assert preview["opened_at"] is None
    assert client.get("note", params={"path": path}).json()["opened_at"]
    data = {
        "path": path,
        "expected": preview["content_hash"],
        "body": preview["body"],
        "title": "변경한 제목",
    }
    response = client.put("note", json=data)
    assert response.status_code == 200, response.text
    current = client.get("note", params={"path": path}).json()
    assert current["body"].strip().startswith("# 변경한 제목\n")
    assert "## 주제" in current["body"] and "원래 제목" not in current["body"]
    assert len(current["versions"]) == 2


def test_slow_reader_and_indexer_cannot_republish_an_old_revision(library, client):
    from src.api.exceptions import DatabaseException
    from src.indexing.infrastructure.indexing_repository import (
        PostgresIndexingRepository,
    )

    path = post(client, "note", title="검토 중", body="첫 내용", request_id="race")["path"]
    lib = library
    original = lib.storage.read_text(path)
    repo = PostgresIndexingRepository(Database())
    observed = repo.observe_document(path)
    read = lib.storage.read_text

    pending = True

    def late_response(file_path):
        nonlocal pending
        captured = read(file_path)
        if not pending:
            return captured
        pending = False
        # Simulate storage returning an older GET after another request has saved.
        lib.writer.write(path, "최신 내용", previous=original, version=observed)
        return captured

    with patch.object(lib.storage, "read_text", side_effect=late_response):
        assert client.get("note", params={"path": path}).status_code == 409
    with pytest.raises(DatabaseException, match="문서가 변경"):
        repo.replace_document(path, [], [], original, observed=observed)
    with pytest.raises(DatabaseException, match="문서가 변경"):
        repo.delete_document(path, observed=observed)
    assert client.get("search", params={"q": "최신"}).json()["total"] == 1
    assert client.get("search", params={"q": "첫 내용"}).json()["total"] == 0


def test_retry_after_enqueue_outage_and_post_commit_disconnect(library):
    from src.api.exceptions import DatabaseException

    lib = library
    payload = dict(
        title="장애 복구", description="등록", content="본문", tags=[], client_request_id="durable-case"
    )
    with patch.object(lib.queue, "enqueue", side_effect=ConnectionError()), pytest.raises(DatabaseException):
        lib.commit(**payload)
    result = lib.commit(**payload)
    assert len(lib.storage.files) == 1 and len(lib.queue.list_jobs()) == 1
    assert lib.commit(**payload)["idempotent_replay"]
    assert lib.handler.retry(10, False)["processed"] == 1
    repo = BaselineRepository(lib.db)
    service = BaselineService(lib.owner, lib.storage, repo)
    draft = service.prepare(name="검토", version="v1", purpose="확정", source_paths=[result["qa_file_path"]])
    confirmed = repo.confirm

    def commit_then_disconnect(*args):
        confirmed(*args)
        raise ConnectionError("ack lost")

    with patch.object(repo, "confirm", side_effect=commit_then_disconnect), pytest.raises(ConnectionError):
        service.confirm(draft["draft_id"])
    assert "baselines/검토/v1/baseline.yaml" in lib.storage.files
    assert lib.rows("SELECT count(*) FROM knowledge_baseline_releases WHERE owner_id=%s", (lib.owner,)) == [
        (1,)
    ]


def test_upgrade_v29_preserves_originals_and_isolates_implicit_public_data(database):
    from pathlib import Path

    from src.core.database.migrations import MIGRATIONS

    db = Database()
    db.schema = "legacy_" + uuid4().hex
    release = uuid4()
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {db.schema}")
        try:
            run_database_migrations(db, [m for m in MIGRATIONS if m.version <= 29])
            with db.cursor() as cur:
                rows = [
                    ("legacy", "topics/implicit.md", "{}"),
                    ("legacy", "topics/public.md", '{"visibility":"public"}'),
                    ("legacy", "qa/journal.md", '{"visibility":"public"}'),
                    ("SYSTEM", "topics/system.md", '{"visibility":"public"}'),
                ]
                cur.executemany(
                    """
                    INSERT INTO knowledge_documents
                    (owner_id,file_path,raw_frontmatter,doc_type,visibility,title,content,parent_content,content_hash)
                    VALUES(%s,%s,%s::jsonb,'topic','public','주문','내용','내용',repeat('a',64))
                """,
                    rows,
                )
                cur.execute(
                    """INSERT INTO knowledge_baseline_releases
                     (release_id,owner_id,name,version,purpose,directory_path,manifest_hash)
                     VALUES(%s,'legacy','old','v1','기존','baselines/old/v1',repeat('a',64))""",
                    (release,),
                )
                cur.execute(
                    """INSERT INTO knowledge_baseline_documents
                     (release_id,owner_id,file_path,snapshot_path,chunk_index,doc_type,title,content,parent_content,content_hash)
                     SELECT %s,'legacy','topics/public.md','copy',n,'topic','주문','단락'||n,'본문',repeat('a',64)
                     FROM generate_series(0,1) n""",
                    (release,),
                )
                preflight = Path(__file__).parents[1] / "scripts" / "knowledge-preflight.sql"
                cur.execute(preflight.read_text(encoding="utf-8"))
                reports = []
                while cur.nextset():
                    if cur.description:
                        reports.append(cur.fetchall())
                assert reports[0] == [(29,)]
                assert reports[1] == [(4, 1, 1, 1, 3)]
            assert run_database_migrations(db, [m for m in MIGRATIONS if m.version <= 31]) == [30, 31]
            assert run_database_migrations(db) == [32, 33, 34, 35]
            assert run_database_migrations(db) == []
            with db.cursor() as cur:
                cur.execute("SELECT file_path FROM knowledge_live_documents WHERE explicitly_public")
                assert cur.fetchall() == [("topics/public.md",)]
                cur.execute("SELECT count(*) FROM knowledge_documents WHERE visibility='public'")
                assert cur.fetchone() == (4,)
                cur.execute("SELECT count(DISTINCT id), count(*) FROM knowledge_baseline_documents")
                assert cur.fetchone() == (2, 2)
                cur.execute("SELECT count(*) FROM knowledge_library_catalog WHERE owner_id='legacy'")
                assert cur.fetchone() == (3,)
        finally:
            db.close()
            conn.execute(f"DROP SCHEMA {db.schema} CASCADE")


def test_workspace_and_mcp_reject_the_same_snapshot_corruption(library, client):
    from src.api.exceptions import InvalidArgumentException
    from src.api.handlers.support import BaselineApiHandler

    lib = library
    path = post(client, "note", title="거래 조건", body="승인취소 단일 처리", request_id="mcp-search")["path"]
    lib.handler.retry(10, False)
    service = BaselineService(lib.owner, lib.storage, BaselineRepository(lib.db))
    draft = service.prepare(name="거래", version="v1", purpose="검토", source_paths=[path])
    release = service.confirm(draft["draft_id"])
    identifier = release["release_id"]
    api = BaselineApiHandler(
        lambda: (lib.owner, lib.db, service),
        BaselineSearcher,
        lambda: lib.emb,
        lambda results: results[0]["content"],
        MagicMock(),
    )
    endpoint = "baselines/" + identifier + "/search?q=승인취소"
    assert "승인취소" in api.search("승인취소", identifier, 5)
    assert client.get(endpoint).json()["status"] == "matched"
    lib.storage.files[release["documents"][0]["snapshot_path"]] = "바뀐 확정본"
    with pytest.raises(InvalidArgumentException, match="해시"):
        api.search("승인취소", identifier, 5)
    assert client.get(endpoint).status_code == 409
    assert client.get("baselines/" + identifier).json()["verified"] is False


def test_first_visit_requires_storage_for_writes_but_can_still_browse(database):
    owner = "new-" + uuid4().hex

    async def auth(header, session):
        return owner

    app = FastAPI()
    app.include_router(create_library_router(auth, lambda o: Workspace(o, Database(), {})))
    with TestClient(app, base_url="http://testserver/api/library/") as client:
        home = client.get("home")
        assert home.status_code == 200, home.text
        assert home.json()["configured"] is False
        assert home.json()["stats"]["documents"] == 0
        assert client.get("search").json()["items"] == []
        assert client.get("review").json()["pairs"] == []
        assert client.get("baselines").json()["drafts"] == []
        result = client.post("note", json={"title": "첫 기록", "body": "첫 글", "request_id": "1"})
        assert result.status_code == 409 and result.headers.get("X-Knowledge-Setup") == "storage"
        assert "설정" in result.json()["detail"]
        assert client.get("status").json()["jobs"] == []


def test_open_feedback_and_explicit_adoption_have_different_counts(library, client):
    from src.retrieval.domain.formatter import format_retrieved_documents
    from src.retrieval.feedback import SearchFeedbackService

    path = post(client, "note", title="질문", body="공통 조건", request_id="behavior")["path"]
    feedback = SearchFeedbackService(library.db)
    event = client.get("search?q=공통").json()["search_id"]
    opened = feedback.record_behavior(library.owner, event, "open", path, 1)
    assert opened["activity"] == {"opened": 1, "adopted": 0}
    feedback.submit(
        library.owner,
        event,
        relevant_paths=[path],
        irrelevant_paths=[],
        expected_no_answer=False,
        satisfaction="satisfied",
    )
    doc = client.get("note", params={"path": path}).json()
    assert doc["activity"] == {"opened": 1, "adopted": 0}
    for _ in range(2):
        cited = feedback.record_behavior(library.owner, event, "cite", path)
        assert cited["activity"] == {"opened": 1, "adopted": 1}
    assert client.get("note", params={"path": path}).json()["activity"] == {"opened": 1, "adopted": 1}
    rendered = format_retrieved_documents(
        [
            {
                "file_path": path,
                "doc_type": "note",
                "title": "질문",
                "tags": [],
                "content": "첫 근거",
                "retrieval_kind": "baseline",
                "citation_count": 0,
            }
        ]
    )
    assert "Citation Count" not in rendered and "Previous Retrieval" not in rendered


def test_storage_only_originals_are_discoverable_without_writes_or_reindex(library, client):
    storage = library.storage
    saved = post(client, "note", title="기존 자료", body="원래 기록", request_id="catalogued")
    archived = post(client, "note", title="보관 자료", body="숨긴 기록", request_id="archived")
    archived = client.get("note", params={"path": archived["path"]}).json()
    post(client, "archive", path=archived["path"], expected=archived["content_hash"], archived=True)
    missing = "topics/아직_미등록.md"
    storage.write_text(missing, "---\ntitle: 미등록 주제\n---\n원문입니다.")
    storage.write_text("qa/files/기존 문서.md", "별도 원문")
    storage.write_text("qa/../invalid.md", "경로")
    storage.write_text("baselines/no.md", "제외")
    storage.write_text("qa/file.jpg", "이미지")
    before = dict(storage.files)
    jobs = len(library.queue.list_jobs())
    with patch.object(storage, "read_text", side_effect=AssertionError("목록 조회는 원문을 읽지 않습니다.")):
        data = client.get("search?scope=storage&size=1").json()
        assert data["total"] == 3 and data["unlisted"] == 2 and len(data["items"]) == 1
        assert data["items"][0]["storage_only"] and data["items"][0]["visibility"] is None
        assert data["warning"] and not data["search_id"]
        assert (
            client.get("search?scope=storage&section=topics&q=미등록").json()["items"][0]["path"] == missing
        )
        assert client.get("search?scope=storage&q=기존 자료").json()["items"][0]["path"] == saved["path"]
        assert client.get("search?scope=storage", headers={"Authorization": "other"}).json()["total"] == 0
        assert client.get("search").json()["total"] == 1
    original = client.get("note", params={"path": missing}).json()
    assert original["body"].strip() == "원문입니다." and original["visibility"] == "private"
    assert client.get("search?scope=storage").json()["unlisted"] == 1
    assert client.get("search?q=미등록").json()["total"] == 1
    assert before == storage.files and len(library.queue.list_jobs()) == jobs
    with patch.object(storage, "list_files", side_effect=ConnectionError()):
        assert client.get("search?scope=storage").status_code == 503
        assert client.get("search").json()["total"] == 2


def test_same_path_shared_graph_and_counters(library):
    from src.retrieval.infrastructure.retrieval_repository import PostgresRetrievalRepository

    repo = PostgresRetrievalRepository(library.db)
    mine, other = library.owner, "s-" + uuid4().hex
    path = "topics/collision.md"
    with library.db.cursor() as cur:
        for owner in (mine, other):
            for name in ("collision", "destination"):
                cur.execute("""
                    INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,
                        parent_content,content_hash,raw_frontmatter,visibility)
                    VALUES (%s,%s,%s,'topic','collisionword','text','v','{"visibility":"public"}','public')
                """, (owner, f"topics/{name}.md", name))
            cur.execute("INSERT INTO knowledge_edges(owner_id,source_path,target_topic) VALUES (%s,%s,'destination')",
                        (owner, path))
    assert {d["owner_id"] for d in repo.keyword_search("collisionword")} == {mine, other}
    assert [d["owner_id"] for d in repo.get_connected_documents([(other, path)])] == [other]
    repo.increment_citation_count([(mine, path), (other, path)])
    assert library.rows("SELECT owner_id,citation_count FROM knowledge_citations WHERE file_path=%s",
                        (path,)) == [(mine, 1)]


def test_catalog_literal_terms_legacy_sections_and_generated_text(library, client):
    note = {"title": "alpha", "body": "word!_100% and a\\b", "tags": ["blue"], "request_id": "needle"}
    assert client.post("note", json=note).status_code == 201
    for query in ("alpha blue", "word!_100%", "100%", "a\\b", "word!_"):
        assert client.get("search", params={"q": query, "section": "qa"}).json()["total"] == 1
    assert client.get("search", params={"q": "alpha%"}).json()["total"] == 0
    with library.db.cursor() as cur:
        cur.execute("""
            INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,
                                             chunk_index,content_hash)
            VALUES (%s,'qa/legacy.md','old','qa','a','first',0,'v'),
                   (%s,'qa/legacy.md','old','qa','b','second',1,'v')
        """, (library.owner, library.owner))
    matches = client.get("search", params={"q": "first second"}).json()
    assert [row["path"] for row in matches["items"]] == ["qa/legacy.md"]


def test_topic_batch_is_idempotent_and_repairs_changed_metadata(library):
    from src.indexing.domain.inventory import TopicSyncCommand
    from src.indexing.infrastructure.indexing_repository import PostgresIndexingRepository

    repo = PostgresIndexingRepository(library.db)
    a = TopicSyncCommand("a", "first", "topics/first/a.md")
    b = TopicSyncCommand("b", "first", "topics/first/b.md")
    moved = TopicSyncCommand("a", "last", "topics/last/a.md")
    sql = """SELECT topic_name,category,file_path,xmin::text FROM knowledge_topics
             WHERE owner_id=%s ORDER BY topic_name"""
    repo.upsert_topics([a, b])
    before = library.rows(sql, (library.owner,))
    assert len(before) == 2
    repo.upsert_topics([a, b])
    assert library.rows(sql, (library.owner,)) == before
    repo.upsert_topics([a, b, moved])
    after = library.rows(sql, (library.owner,))
    assert after[0][:3] == ("a", "last", moved.file_path)
    assert after[1] == before[1]


def test_legacy_preview_deduplicates_exact_sections_in_first_chunk_order(library, client):
    path = "topics/preview-" + uuid4().hex + ".md"
    with library.db.cursor() as cur:
        cur.executemany("""
            INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,
                                             chunk_index,content_hash,raw_frontmatter,visibility)
            VALUES (%s,%s,'목차','topic','child',%s,%s,'v','{"visibility":"public"}','public')
        """, [(library.owner, path, text, index) for index, text in
              [(3, "가"), (1, "가"), (0, "한글"), (2, "가"), (4, "끝")]])
    personal = client.get("search", params={"q": "한글 끝"}).json()
    assert personal["items"][0]["snippet"] == "한글 가 가 끝"
    headers = {"Authorization": "preview-visitor"}
    item = client.get("search", params={"scope": "shared", "q": path}, headers=headers).json()["items"][0]
    assert item["snippet"] == personal["items"][0]["snippet"]
    assert client.get(f"shared/{item['shared_id']}", headers=headers).json()["body"] == "한글\n\n가\n\n가\n\n끝"
    with library.db.cursor() as cur:
        cur.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash)
            VALUES (%s,%s,'목차','{}','개인 문서함 본문','v')
        """, (library.owner, path))
    projected = client.get("search", params={"scope": "shared", "q": "끝"}, headers=headers).json()
    item = next(item for item in projected["items"] if item["path"] == path)
    assert item["snippet"] == "한글"


def _check_cursor_walk(client, filters, expected, key="path"):
    size = 2
    pages = [expected[i:i + size] for i in range(0, len(expected), size)]
    request = dict(**filters, size=size, include_total=False)

    def fetch(cursor, number):
        params = dict(request, cursor=cursor) if cursor else request
        response = client.get("search", params=params)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["page"] == number
        assert [item[key] for item in data["items"]] == pages[number - 1]
        assert bool(data["next_cursor"]) == (number < len(pages))
        assert bool(data["prev_cursor"]) == (number > 1)
        assert data["total"] is None
        return data

    page = fetch(None, 1)
    for n in range(2, len(pages) + 1):
        page = fetch(page["next_cursor"], n)
    for n in reversed(range(1, len(pages))):
        page = fetch(page["prev_cursor"], n)
    assert client.get("search/count", params=filters).json()["total"] == len(expected)
    return page["next_cursor"]


def test_ranked_keyword_cursor_across_catalog_and_legacy_ties(library, client):
    paths = [f"qa/cursor-{n}.md" for n in range(10)]
    titles = ["별자리", "별자리", "별자리", "별자리 지도", "별자리 지도", "지도", "밤하늘", "지도", "기타", "기타"]
    with library.db.cursor() as cur:
        for n, (path, title) in enumerate(zip(paths, titles)):
            body = "별자리" if n < 8 else "no match"
            if n % 2 == 0:
                cur.execute("""
                    INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,
                        content_hash,updated_at) VALUES (%s,%s,%s,'{}',%s,'v','2026-01-02')
                """, (library.owner, path, title, body))
            # Odd paths are unprojected. A stale chunk must not reintroduce a
            # duplicate or let an old body match for a catalog path.
            cur.execute("""
                INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,
                    content_hash,updated_at) VALUES (%s,%s,%s,'qa','x',%s,'old','2026-01-02')
            """, (library.owner, path, title, "별자리" if n % 2 == 0 else body))
        cur.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,
                content_hash,updated_at,archived_at)
            SELECT %s,'qa/past-'||i||'.md','별자리','{}','보관','v','2026-01-02',now()
            FROM generate_series(1,3) i
        """, (library.owner,))
    filters = {"q": "별자리", "section": "qa"}
    with patch("src.library.catalog.SearchFeedbackService") as feedback:
        feedback.return_value.record_event.return_value = "test"
        cursor = _check_cursor_walk(client, filters, paths[:8])
        assert feedback.return_value.record_event.call_count == 7  # count has no side effects
        assert all(len(call.args[2]) == 2 for call in feedback.return_value.record_event.call_args_list)
        legacy = client.get("search", params=dict(filters, size=2, page=3)).json()
        assert legacy["total"] == 8 and [item["path"] for item in legacy["items"]] == paths[4:6]
        assert legacy["next_cursor"] and legacy["prev_cursor"]
        assert client.get("search", params=dict(filters, size=2, cursor=cursor, include_total=True)).json()["total"] == 8
        for changed in ({"page": 2}, {"q": "별"}, {"section": "all"}, {"scope": "archive"}, {"size": 1}):
            params = dict(filters, size=2, cursor=cursor) | changed
            assert client.get("search", params=params).status_code == 422
        assert client.get("search", params=dict(filters, size=2, cursor=cursor),
                          headers={"Authorization": "other"}).status_code == 422
        assert client.get("search", params=dict(filters, semantic=True, cursor=cursor)).status_code == 422
        assert client.get("search/count", params=dict(filters, semantic=True)).status_code == 422
    _check_cursor_walk(client, dict(filters, scope="archive"), [f"qa/past-{n}.md" for n in range(1, 4)])


def test_cursor_survives_newer_insert_and_shared_same_path_ties(library, client):
    path = f"topics/shared-{uuid4().hex}.md"
    with library.db.cursor() as cur:
        cur.execute("""
            INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,
                content_hash,updated_at,visibility,raw_frontmatter)
            SELECT %s||i,%s,'shared title','topic','x','text','v',NULL,'public',
                   CASE WHEN i <= 5 THEN '{"visibility":"public"}'::jsonb ELSE '{}'::jsonb END
            FROM generate_series(1,6) i RETURNING id
        """, (library.owner, path))
        ids = sorted(row[0] for row in cur.fetchall())[:5]
        cur.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash,updated_at)
            SELECT %s,'qa/'||i||'.md','x','{}','y','v','2026-01-01' FROM generate_series(1,5) i
        """, (library.owner,))
    _check_cursor_walk(client, {"q": path, "scope": "shared"}, ids, "shared_id")
    first = client.get("search?size=2").json()
    assert first["total"] is None
    with library.db.cursor() as cur:
        cur.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash,updated_at)
            VALUES (%s,'qa/0.md','new','{}','y','v','2026-02-01')
        """, (library.owner,))
    second = client.get("search", params={"cursor": first["next_cursor"], "size": 2}).json()
    assert [item["path"] for item in second["items"]] == ["qa/3.md", "qa/4.md"]
    assert client.get("search/count").json()["total"] == 6


def test_storage_cursor_preserves_unlisted_first_and_separate_totals(library, client):
    paths = [f"qa/file-{n}.md" for n in range(5)]
    for path in paths:
        library.storage.write_text(path, "text")
    with library.db.cursor() as cur:
        cur.executemany("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash)
            VALUES (%s,%s,'listed','{}','text','v')
        """, [(library.owner, paths[i]) for i in (1, 4)])
    with patch.object(library.storage, "read_text", side_effect=AssertionError):
        _check_cursor_walk(client, {"scope": "storage"}, [paths[i] for i in (3, 2, 0, 4, 1)])
        assert client.get("search/count?scope=storage").json() == {"total": 5, "unlisted": 3}


def test_bm25_probe_retries_for_stale_archived_and_private_hits(library):
    from src.retrieval.infrastructure.retrieval_repository import PostgresRetrievalRepository

    repo = PostgresRetrievalRepository(library.db, owner_only=True)
    word = "bmprobe" + uuid4().hex[:10]
    mine, other = library.owner, "other-" + uuid4().hex
    with library.db.cursor() as cur:
        cur.execute("""
            INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,content_hash)
            SELECT CASE WHEN i < 7 THEN %s ELSE %s END,'qa/high-'||i,'high','qa',
                   repeat(%s||' ',10),'','v' FROM generate_series(1,40) i
        """, (mine, other, word))
        cur.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash,archived_at)
            SELECT %s,'qa/high-'||i,'old','{}','',CASE WHEN i>3 THEN 'edited' ELSE 'v' END,
                   CASE WHEN i<=3 THEN now() END FROM generate_series(1,6) i
        """, (mine,))
        cur.execute("""
            INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,content_hash)
            SELECT %s,'qa/live-'||i,'low','qa',%s||repeat(' text',20*i),'','v' FROM generate_series(1,3) i
        """, (mine, word))
        cur.execute("""
            SELECT file_path, paradedb.score(id) AS rank FROM knowledge_documents
            WHERE id @@@ paradedb.parse(%s) ORDER BY rank DESC
        """, (word,))
        ranked = cur.fetchall()
        assert len(ranked) == 43 and all(path.startswith("qa/high-") for path, _ in ranked[:4])
        eligible = [(path, score) for path, score in ranked if path.startswith("qa/live-")]
        cur.execute(repo._bm25_sql(), dict(query=word, owner=mine, limit=2, probe=4))
        assert [(row[1], row[-1]) for row in cur.fetchall()] == eligible[:2]
    for k in (1, 2, 10):
        hits = repo.keyword_search(word, k)
        assert [(hit["file_path"], hit["rank"]) for hit in hits] == eligible[:k]
    with patch.object(repo, "_get_owner_id", return_value="unrelated"):
        assert repo.keyword_search(word, 2) == []


def test_similarity_top_ten_distinct_live_notes_not_keyword_matches(library, client):
    from pgvector import Vector

    owner = library.owner
    other = "other-" + uuid4().hex
    query = "산사태"

    def vector(x, y):
        return Vector([x, y] + [0.0] * (EMBEDDING_DIM - 2))

    with library.db.cursor() as cur:
        def chunk(path, embedding, *, n=0, who=owner, title="지형", revision="v"):
            cur.execute("""
                INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,
                    chunk_index,content_hash,embedding,visibility,raw_frontmatter)
                VALUES (%s,%s,%s,'topic',%s,'앞 문단',%s,%s,%b,'public','{"visibility":"public"}')
            """, (who, path, title, f"검색 문단 {n}", n, revision, embedding))

        # Higher-scoring rows outside the selected scope cannot take a slot.
        chunk("topics/foreign.md", vector(1, 0), who=other)
        chunk("baselines/release.md", vector(1, 0))
        chunk("baseline-drafts/draft.md", vector(1, 0))
        chunk("qa/orphan.md", vector(1, 0), n=4)
        chunk("qa/archived.md", vector(1, 0))
        chunk("topics/stale.md", vector(1, 0))
        chunk("qa/exact.md", vector(0, 1), title=query)
        chunk("topics/no-vector.md", None, title=query)
        chunk("qa/long.md", vector(0, 1))
        # More than a full nearest-neighbor batch comes from one note.
        for n in range(1, 56):
            chunk("qa/long.md", vector(1, n / 1000), n=n, title="문단 제목")
        for n in range(1, 13):
            chunk(f"topics/{n}.md", vector(1, n / 10))
        cur.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash,archived_at)
            VALUES (%s,'qa/archived.md','보관','{}','본문','v',now()),
                   (%s,'topics/stale.md','수정','{}','본문','new',NULL),
                   (%s,'qa/long.md','원문 제목','{"tags":["지구"]}','앞 문단','v',NULL)
        """, (owner, owner, owner))

    def similar(**options):
        response = client.get("search", params={"q": query, "semantic": 1, **options})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["size"] == 10 and result["page"] == 1
        assert result["next_cursor"] is result["prev_cursor"] is None
        assert result["total"] == len(result["items"]) <= 10
        assert result["search_id"] and result["warning"] is None
        return result

    result = similar(size=50, include_total=True)
    items = result["items"]
    assert [row["path"] for row in items] == ["qa/long.md", *[f"topics/{n}.md" for n in range(1, 10)]]
    assert all(row["semantic"] and "owner_id" not in row for row in items)
    scores = [row["vector_similarity"] for row in items]
    assert all(a > b for a, b in zip(scores, scores[1:]))
    assert items[0]["title"] == "원문 제목" and items[0]["tags"] == ["지구"]
    assert items[0]["snippet"] == "검색 문단 1"
    assert [row["path"] for row in similar(section="topics")["items"]] == [
        f"topics/{n}.md" for n in range(1, 11)
    ]
    assert [row["path"] for row in similar(section="qa")["items"]] == ["qa/long.md"]
    assert not client.get("search", params={"q": query, "semantic": 1},
                          headers={"Authorization": "empty-scope"}).json()["items"]
    keyword = client.get("search", params={"q": query}).json()
    assert {row["path"] for row in keyword["items"]} == {"qa/exact.md", "topics/no-vector.md"}
    assert all(not row["semantic"] for row in keyword["items"])
    assert library.rows("""
        SELECT pipeline_version,result_count FROM knowledge_search_events
        WHERE owner_id=%s AND search_id=%s
    """, (owner, result["search_id"])) == [("personal-similarity-v1", 10)]
    feedback = library.rows("""
        SELECT file_path,chunk_index,retrieval_sources,vector_score,lexical_score
        FROM knowledge_search_candidates WHERE search_id=%s ORDER BY final_rank
    """, (result["search_id"],))
    assert [row[0] for row in feedback] == [row["path"] for row in items]
    assert feedback[0][1:] == (1, ["vector"], pytest.approx(scores[0]), 0)
    assert not library.rows("SELECT 1 FROM knowledge_citations WHERE owner_id=%s", (owner,))


def test_similarity_errors_never_substitute_keyword_results(library, client):
    post(client, "note", title="검색어", body="정확히 일치", request_id="similarity-offline")
    params = {"q": "검색어", "semantic": True}
    with patch.object(library.emb, "embed_text", side_effect=ConnectionError("offline")) as embed:
        for scope in ("shared", "archive", "storage"):
            assert client.get("search", params=dict(params, scope=scope)).status_code == 422
        assert client.get("search", params=dict(params, page=2)).status_code == 422
        assert client.get("search/count", params=params).status_code == 422
        assert client.get("search", params={"q": " ", "semantic": True}).json()["items"] == []
        embed.assert_not_called()
        failed = client.get("search", params=params).json()
        assert failed["items"] == [] and failed["search_id"] is None and failed["warning"]
        assert "유사도" in failed["warning"] and "offline" not in failed["warning"]
        assert client.get("search?q=검색어").json()["total"] == 1
        embed.assert_called_once_with("검색어")
