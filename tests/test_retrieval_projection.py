from src.retrieval.domain.policy import RetrievalPolicy
from src.retrieval.domain.projection import filter_candidates, project_direct_documents


def test_raw_signal_filter_accepts_either_vector_or_lexical_threshold():
    policy = RetrievalPolicy(similarity_threshold=0.5, lexical_rank_threshold=0.05)
    documents = [
        {"file_path": "vector", "vector_similarity": 0.5, "lexical_rank": 0.0},
        {"file_path": "lexical", "vector_similarity": 0.0, "lexical_rank": 0.05},
        {"file_path": "weak", "vector_similarity": 0.49, "lexical_rank": 0.049},
    ]

    assert [item["file_path"] for item in filter_candidates(
        documents, policy, reranked=False,
    )] == ["vector", "lexical"]


def test_reranked_filter_uses_only_reranker_absolute_score():
    policy = RetrievalPolicy(similarity_threshold=0.5)
    documents = [
        {"file_path": "keep", "reranker_score": 0.5, "vector_similarity": 0.0},
        {"file_path": "drop", "reranker_score": 0.49, "vector_similarity": 1.0},
    ]

    assert [item["file_path"] for item in filter_candidates(
        documents, policy, reranked=True,
    )] == ["keep"]


def test_direct_projection_is_immutable_deduplicated_and_limit_bounded():
    source = {
        "file_path": "qa/a.md", "doc_type": "qa", "title": "A",
        "content": "child", "parent_content": "parent", "vector_similarity": 0.7,
    }
    documents, paths = project_direct_documents([source, source | {"content": "other"}], 1)

    assert paths == ("qa/a.md",)
    assert documents[0]["content"] == "parent"
    assert documents[0]["retrieval_kind"] == "direct"
    assert "retrieval_kind" not in source


def test_same_path_across_owners_keeps_scores_and_graph_separate():
    from src.retrieval.domain.model import RankFusion, GraphExpansionPolicy
    from src.retrieval.domain.projection import project_graph_context

    a = dict(owner_id="a", file_path="topics/x.md", title="A", content="first",
             doc_type="topic", similarity=.9)
    b = dict(a, owner_id="b", title="B", content="second", rank=.8)
    ranked = RankFusion.rrf_fusion([a], [b])
    assert len(ranked) == 2
    assert {d["title"]: d["search_sources"] for d in ranked} == {"A": ["vector"], "B": ["keyword"]}
    docs, keys = project_direct_documents(ranked, 5)
    assert set(keys) == {("a", "topics/x.md"), ("b", "topics/x.md")}
    assert GraphExpansionPolicy.strong_seed_paths(docs) == list(keys)
    assert [d["title"] for d in project_graph_context([a, b], {("a", "topics/x.md")})] == ["B"]
    assert project_direct_documents(ranked, 0) == ([], ())


def test_limit_is_checked_before_embedding():
    import pytest
    from src.retrieval.application.service import WikiSearcher

    for limit in (0, -1, 51):
        with pytest.raises(ValueError, match="limit"):
            WikiSearcher(None, None, RetrievalPolicy()).search("test", limit)
