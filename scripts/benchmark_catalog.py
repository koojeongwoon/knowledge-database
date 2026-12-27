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


def measure(ws, size, repeats, legacy):
    if legacy:
        ws.db.execute("""
            INSERT INTO knowledge_documents(owner_id,file_path,title,doc_type,content,parent_content,
                                              content_hash,chunk_index)
            SELECT 'benchmark','topics/'||i,'note'||i,'topic','text',repeat('지식 검색 자료 ',30)
                   || CASE WHEN i %% 1000=0 AND n=4 THEN '희귀단어' ELSE '' END,'hash',n
            FROM generate_series(1,%s) i CROSS JOIN generate_series(0,4) n
            ON CONFLICT DO NOTHING
        """, (size,))
        ws.db.execute("VACUUM ANALYZE knowledge_documents")
    else:
        ws.db.execute("""
            INSERT INTO knowledge_library_documents(owner_id,file_path,title,metadata,body,content_hash)
            SELECT 'benchmark','topics/'||i,'note'||i,'{}',repeat('지식 검색 자료 ',150)
                   || CASE WHEN i %% 1000=0 THEN '희귀단어' ELSE '' END,'hash'
            FROM generate_series(1,%s) i ON CONFLICT DO NOTHING
        """, (size,))
        ws.db.execute("VACUUM ANALYZE knowledge_library_documents")
    for query, count in [("", size), ("자료", size), ("희귀단어", size // 1000), ("미일치", 0)]:
        samples = []
        for _ in range(repeats + 1):
            start = perf_counter()
            result = search(ws, query=query)
            samples.append((perf_counter() - start) * 1000)
            if result["total"] != count or result["warning"]:
                raise RuntimeError((query, count, result["total"], result["warning"]))
        print(json.dumps(dict(documents=size, query=query, hits=count,
                              median_ms=round(median(samples[1:]), 2)), ensure_ascii=False), flush=True)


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
