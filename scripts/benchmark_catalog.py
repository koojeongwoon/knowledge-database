"""Run with python -m scripts.benchmark_catalog on a disposable loopback cluster."""
import argparse
from contextlib import contextmanager
import json
import os
from statistics import median
from time import perf_counter
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from src.core.database.migrations import run_database_migrations
from src.library.catalog import search
from src.retrieval.infrastructure.retrieval_repository import PostgresRetrievalRepository


class Fixture:
    owner = "benchmark"
    configured = True

    def __init__(self, conn):
        self.db = conn

    @contextmanager
    def transaction(self):
        with self.db.transaction(), self.db.cursor() as cur:
            yield cur

    def rows(self, query, args):
        with self.db.cursor(row_factory=dict_row) as cur:
            return cur.execute(query, args).fetchall()

    def one(self, query, args):
        return self.rows(query, args)[0]


def timed(ws, repeats, **kwargs):
    samples = []
    for _ in range(repeats + 1):
        start = perf_counter()
        result = search(ws, **kwargs)
        samples.append((perf_counter() - start) * 1000)
        if result["warning"]:
            raise RuntimeError(result["warning"])
    return result, round(median(samples[1:]), 2)


def measure_bm25(ws, size, repeats):
    repository = PostgresRetrievalRepository(ws.db)
    samples = []
    with patch.object(repository, "_get_owner_id", return_value=ws.owner):
        for _ in range(repeats + 1):
            start = perf_counter()
            rows = repository.keyword_search("commonterm", 20)
            samples.append((perf_counter() - start) * 1000)
            if len(rows) != min(20, size * 5):
                raise RuntimeError("BM25 result count mismatch")
    plan = ws.db.execute(
        "EXPLAIN (ANALYZE, TIMING OFF) " + repository._bm25_sql(),
        dict(query="commonterm", limit=20, probe=40, owner=ws.owner),
        prepare=False,
    )
    details = [line.strip() for line, in plan
               if any(label in line for label in ("Exec Method", "TopK Limit", "Heap Fetches"))]
    print(json.dumps(dict(chunks=size * 5, bm25_ms=round(median(samples[1:]), 2), plan=details)), flush=True)


def measure(ws, size, repeats, legacy):
    if legacy:
        ws.db.execute("""
            INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,
                                              content_hash,chunk_index)
            SELECT 'benchmark','topics/'||i,'note'||i,'topic','commonterm',repeat('지식 검색 자료 ',30)
                   || '공통키워드'
                   || CASE WHEN i %% 1000=0 AND n=4 THEN '희귀단어' ELSE '' END,'hash',n
            FROM generate_series(1,%s) i CROSS JOIN generate_series(0,4) n
            ON CONFLICT DO NOTHING
        """, (size,))
        ws.db.execute("VACUUM ANALYZE knowledge_documents")
    else:
        ws.db.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash)
            SELECT 'benchmark','topics/'||i,'note'||i,'{}',repeat('지식 검색 자료 ',150) || '공통키워드'
                   || CASE WHEN i %% 1000=0 THEN '희귀단어' ELSE '' END,'hash'
            FROM generate_series(1,%s) i ON CONFLICT DO NOTHING
        """, (size,))
        ws.db.execute("VACUUM ANALYZE knowledge_library_documents")
    for query, count in [("", size), ("자료", size), ("공통키워드", size),
                         ("희귀단어", size // 1000), ("미일치", 0)]:
        first, first_ms = timed(ws, repeats, query=query, include_total=False)
        if (len(first["items"]) != min(20, count) or bool(first["next_cursor"]) != (count > 20)
                or first["total"] != (count if count <= 20 else None)):
            raise RuntimeError((query, "first page", count))
        next_ms = None
        if first["next_cursor"]:
            second, next_ms = timed(ws, repeats, query=query, cursor=first["next_cursor"])
            paths = {item["path"] for item in first["items"] + second["items"]}
            if len(paths) != min(40, count) or not second["prev_cursor"]:
                raise RuntimeError((query, "cursor", count))
        total, count_ms = timed(ws, repeats, query=query, count_only=True)
        if total["total"] != count:
            raise RuntimeError((query, "count", count, total["total"]))
        print(json.dumps(dict(documents=size, query=query, hits=count, first_ms=first_ms,
                              next_ms=next_ms, count_ms=count_ms), ensure_ascii=False), flush=True)
    if legacy:
        measure_bm25(ws, size, repeats)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy", action="store_true")
    parser.add_argument("--sizes", nargs="+", type=int, default=[1000, 10000, 100000])
    parser.add_argument("--repeats", type=int, default=7)
    options = parser.parse_args()
    url = os.environ["KNOWLEDGE_WORKSPACE_TEST_DATABASE_URL"]
    if urlparse(url).hostname != "127.0.0.1" or min(*options.sizes, options.repeats) < 1:
        parser.error("Use positive sizes and repeats on a disposable loopback database")
    schema = "bench_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as conn:
        for extension in ("vector", "pg_search", "pg_trgm"):
            conn.execute(f"CREATE EXTENSION IF NOT EXISTS {extension} CASCADE")
        conn.execute(f"CREATE SCHEMA {schema}")
        try:
            conn.execute(f"SET search_path TO {schema}, public")
            ws = Fixture(conn)
            run_database_migrations(ws)
            with patch("src.library.catalog.SearchFeedbackService"):
                for size in sorted(set(options.sizes)):
                    measure(ws, size, options.repeats, options.legacy)
        finally:
            conn.execute(f"DROP SCHEMA {schema} CASCADE")


if __name__ == "__main__":
    main()
