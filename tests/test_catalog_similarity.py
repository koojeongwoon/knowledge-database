"""Vector-only behavior must also be covered without an optional PostgreSQL fixture."""

from unittest.mock import Mock, patch

import pytest

from src.library import catalog, similarity


def test_vector_mode_does_not_build_a_keyword_query_count_or_cursor():
    ws = Mock(owner="viewer", configured=True)
    query = " ".join(f"단어{i}" for i in range(22))
    with (
        patch.object(similarity, "documents", return_value=[]) as nearest,
        patch.object(catalog, "CatalogQuery") as keyword,
        patch.object(catalog, "Page") as page,
        patch.object(catalog, "SearchFeedbackService") as feedback,
    ):
        result = catalog.search(ws, query=query, section="topics", semantic=True, include_total=True)
    ws.embeddings.embed_text.assert_called_once_with(query)
    nearest.assert_called_once_with(ws, "topics", ws.embeddings.embed_text.return_value)
    keyword.assert_not_called()
    page.parse.assert_not_called()
    ws.one.assert_not_called()
    ws.rows.assert_not_called()
    feedback.return_value.record_event.assert_called_once_with("viewer", query, [])
    assert result["items"] == [] and not result["warning"]
    assert result["next_cursor"] is result["prev_cursor"] is None


def test_similarity_retries_only_after_a_full_batch_of_repeated_documents():
    cur = Mock()
    cur.fetchall.side_effect = [
        [(i, "qa/first.md", 0.98) for i in range(40)],
        [(41, "qa/second.md", 0.87), (42, "qa/third.md", 0.05)],
    ]
    with patch.object(similarity, "SIMILARITY_THRESHOLD", 0.35):
        matches = similarity._winners(cur, "viewer", "qa", [1, 0])
    assert matches == {"qa/first.md": (0, 0.98), "qa/second.md": (41, 0.87)}
    assert [c.args[1]["seen"] for c in cur.execute.call_args_list] == [[], ["qa/first.md"]]
    assert all(c.args[1]["prefix"] == "qa/" for c in cur.execute.call_args_list)


@pytest.mark.parametrize("options", [{"page": 2}, {"cursor": "invalid"}, {"scope": "shared"}, {"count_only": True}])
def test_invalid_similarity_requests_are_rejected_before_embedding(options):
    ws = Mock()
    with pytest.raises(ValueError):
        catalog.search(ws, query="문서", semantic=True, **options)
    ws.embeddings.embed_text.assert_not_called()
    ws.db.transaction.assert_not_called()
