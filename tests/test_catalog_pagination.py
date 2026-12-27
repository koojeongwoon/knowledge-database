"""The normal catalog request neither counts matches nor skips earlier pages."""

from unittest.mock import Mock

import pytest

from src.library import catalog
from src.library.catalog_query import CatalogQuery
from src.library.pagination import Page


def test_listing_uses_an_extra_key_without_a_global_count_or_offset():
    ws = Mock(owner="first", configured=True)
    ws.rows.return_value = []
    assert catalog.search(ws, size=10)["total"] == 0
    ws.one.assert_not_called()
    sql, args = ws.rows.call_args.args
    assert "count(" not in sql.lower()
    assert "offset" not in sql.lower()
    assert args["take"] == args["rows"] == 11
    assert "winners AS MATERIALIZED" in sql
    ws.one.return_value = {"total": 101}
    assert catalog.search(ws, query="문서", count_only=True)["total"] == 101
    ws.rows.assert_called_once()
    sql, _ = ws.one.call_args.args
    assert "count(*)" in sql and "ORDER BY" not in sql and "string_agg" not in sql


def test_cursor_binds_scope_and_position_and_seeks_within_timestamp_ties(monkeypatch):
    monkeypatch.setenv("SESSION_ENCRYPTION_KEY", "local-test-secret")
    params = dict(size=2, page=None, context=["owner", "query"])
    page = Page.parse(cursor=None, **params)
    first = page.results([(2, 21, 0, 42, path, None) for path in ("가", "나", "다")], tuple)
    cursor = first["next_cursor"]
    assert first["total"] is None and not first["prev_cursor"]
    more = Page.parse(cursor=cursor, **params)
    assert more.offset == 0 and more.take == 3 and more.number == 2
    plan = CatalogQuery("owner", "mine", "all", "query", ["query"], {})
    sql, _, args = plan.page_sql(more)
    assert "OFFSET" not in sql and "OVER()" not in sql
    assert "(knowledge_catalog_time(d.updated_at), d.file_path) >" in sql
    assert args["file_path"] == "나" and args["updated_key"] == 42
    for change in ({"size": 3}, {"page": 1}, {"context": ["another", "query"]}):
        with pytest.raises(ValueError):
            Page.parse(cursor=cursor, **(params | change))
    for invalid in ("!", cursor + "=", cursor[:-3], "x" * 4097):
        with pytest.raises(ValueError):
            Page.parse(cursor=invalid, **params)
    monkeypatch.setenv("SESSION_ENCRYPTION_KEY", "changed")
    with pytest.raises(ValueError):
        Page.parse(cursor=cursor, **params)
