from src.retrieval.domain.model import DocumentKey
import json
import re
from typing import Dict, List, Any
from pgvector import Vector

from src.wiki.library_repository import check_owner
from src.retrieval.domain.repository import BaseRetrievalRepository


def cosine_similarity(v1: List[float], v2: List[float]) -> float:
    dot = sum(x * y for x, y in zip(v1, v2))
    norm_v1 = sum(x * x for x in v1) ** 0.5
    norm_v2 = sum(y * y for y in v2) ** 0.5
    if norm_v1 * norm_v2 == 0:
        return 0.0
    return dot / (norm_v1 * norm_v2)


class PostgresRetrievalRepository(BaseRetrievalRepository):
    """PostgreSQL 데이터베이스(pgvector 활용)를 타겟으로 지식 검색 및 RAG 문서를 조회하는 구체 인프라 구현체"""
    def __init__(self, db_manager, *, owner_only=False):
        self.owner_only = owner_only
        self.db_manager = db_manager

    def _get_owner_id(self) -> str:
        from src.core.config import current_user_config
        config = current_user_config.get() or {}
        return check_owner(config.get("user_id"))

    def _access(self, alias="d.", *, owner_param="%s"):
        owned = f"{alias}owner_id = {owner_param}"
        return owned if self.owner_only else f"({alias}explicitly_public OR {owned})"

    def _bm25_sql(self):
        # Joins inside the ranked index scan prevent pg_search's native Top-K.
        # Keep only IDs/scores there. Apply *all* access and revision checks
        # before accepting a page, in the same PostgreSQL snapshot.
        visible = f"""
            d.file_path NOT LIKE 'baselines/%%'
            AND d.file_path NOT LIKE 'baseline-drafts/%%'
            AND {self._access(owner_param="%(owner)s")}
        """
        return f"""
            WITH lexical AS MATERIALIZED (
                SELECT id, paradedb.score(id) AS rank
                FROM knowledge_documents
                WHERE id @@@ paradedb.parse(%(query)s)
                ORDER BY rank DESC LIMIT %(probe)s
            ), hits AS MATERIALIZED (
                SELECT l.id, l.rank
                FROM lexical l JOIN knowledge_live_documents d ON d.id=l.id
                WHERE {visible}
                ORDER BY l.rank DESC LIMIT %(limit)s
            ), retry AS (
                SELECT (SELECT count(*) FROM hits) < %(limit)s
                   AND (SELECT count(*) FROM lexical) = %(probe)s AS needed
            ), winners AS MATERIALIZED (
                SELECT * FROM hits WHERE NOT (SELECT needed FROM retry)
                UNION ALL
                -- Only when the prefix is exhausted by filtered hits, rank
                -- all eligible matches so a private or stale hit cannot displace a live one.
                (SELECT d.id, paradedb.score(d.id) AS rank
                 FROM knowledge_live_documents d
                 WHERE (SELECT needed FROM retry)
                   AND d.id @@@ paradedb.parse(%(query)s) AND {visible}
                 ORDER BY rank DESC LIMIT %(limit)s)
            )
            SELECT d.owner_id, d.file_path, d.chunk_index, d.doc_type, d.title, d.description, d.tags,
                   d.content, d.parent_content, d.raw_frontmatter,
                   COALESCE(c.citation_count, 0) AS citation_count, w.rank
            FROM winners w JOIN knowledge_documents d ON d.id=w.id
            LEFT JOIN knowledge_citations c ON d.file_path=c.file_path AND d.owner_id=c.owner_id
            ORDER BY w.rank DESC
        """

    def keyword_search(self, query: str, limit: int = 20) -> List[Dict[str, Any]]:
        owner_id = self._get_owner_id()

        words = re.findall(r'\w+', query, re.UNICODE)
        words = [w for w in words if len(w) > 1]

        if not words:
            return []

        search_query = " OR ".join(words)
        tsquery_str = " | ".join(words)

        with self.db_manager.cursor() as cur:
            # BM25 전문 검색 (pg_search) 시도 후 미지원 시 기존 tsvector 폴백
            try:
                # The index needs to see the bound LIMIT at planning time.
                params = dict(query=search_query, owner=owner_id, limit=limit, probe=limit * 2)
                cur.execute(self._bm25_sql(), params, prepare=False)
            except Exception:
                sql_fallback = f"""
                SELECT d.owner_id, d.file_path, d.chunk_index, d.doc_type, d.title, d.description, d.tags,
                       d.content, d.parent_content, d.raw_frontmatter,
                       COALESCE(c.citation_count, 0) AS citation_count,
                       ts_rank(
                           to_tsvector('simple', coalesce(d.content, '') || ' ' || coalesce(d.title, '')),
                           to_tsquery('simple', %s)
                       ) AS rank
                FROM knowledge_live_documents d
                LEFT JOIN knowledge_citations c ON d.file_path = c.file_path AND d.owner_id = c.owner_id
                WHERE to_tsvector('simple', coalesce(d.content, '') || ' ' || coalesce(d.title, '')) @@ to_tsquery('simple', %s)
                      AND d.file_path NOT LIKE 'baselines/%%'
                      AND d.file_path NOT LIKE 'baseline-drafts/%%'
                      AND {self._access()}
                ORDER BY rank DESC
                LIMIT %s;
                """
                cur.execute(sql_fallback, (tsquery_str, tsquery_str, owner_id, limit))

            columns = [col[0] for col in cur.description]
            results = []
            for row in cur.fetchall():
                doc = dict(zip(columns, row))
                if isinstance(doc.get("raw_frontmatter"), str):
                    doc["raw_frontmatter"] = json.loads(doc["raw_frontmatter"])
                results.append(doc)
              
            return results

    def similarity_search(self, query_embedding: List[float], limit: int = 5) -> List[Dict[str, Any]]:
        owner_id = self._get_owner_id()
        embedding = Vector(query_embedding)
        
        with self.db_manager.transaction() as cur:
            # The pgvector default of 40 cannot supply larger candidate pools.
            # Scope this tuning to one read so pooled connections stay clean.
            breadth = max(100, min(limit * 2, 400))
            cur.execute(f"SET LOCAL hnsw.ef_search = {breadth}")
            query = f"""
            SELECT 
                d.owner_id, d.file_path, d.chunk_index, d.doc_type, d.title, d.description, d.tags, d.content, d.parent_content, d.raw_frontmatter,
                (1 - (d.embedding <=> %b)) AS similarity,
                COALESCE(c.citation_count, 0) AS citation_count
            FROM knowledge_live_documents d
            LEFT JOIN knowledge_citations c ON d.file_path = c.file_path AND d.owner_id = c.owner_id
            WHERE {self._access()}
              AND d.file_path NOT LIKE 'baselines/%%'
              AND d.file_path NOT LIKE 'baseline-drafts/%%'
            ORDER BY d.embedding <=> %b ASC
            LIMIT %s;
            """
            cur.execute(query, (embedding, owner_id, embedding, limit))
            columns = [col[0] for col in cur.description]
            results = []
            for row in cur.fetchall():
                doc = dict(zip(columns, row))
                if isinstance(doc["raw_frontmatter"], str):
                    doc["raw_frontmatter"] = json.loads(doc["raw_frontmatter"])
                results.append(doc)
            return results

    def get_connected_documents(self, file_paths: List[DocumentKey], limit: int = 3) -> List[Dict[str, Any]]:
        if not file_paths:
            return []
            
        owner_id = self._get_owner_id()
        with self.db_manager.cursor() as cur:
            seeds = [(owner_id, key) if isinstance(key, str) else key for key in file_paths]
            cur.execute(f"""
                WITH edges AS (
                    SELECT e.owner_id, lower(e.target_topic) AS target, max(e.weight) AS weight,
                           array_agg(DISTINCT e.source_path) AS sources
                    FROM knowledge_edges e
                    JOIN unnest(%s::text[], %s::text[]) AS seed(owner_id, path)
                      ON seed.owner_id=e.owner_id AND seed.path=e.source_path
                    WHERE e.source_path NOT LIKE 'baselines/%%'
                      AND e.source_path NOT LIKE 'baseline-drafts/%%'
                      AND EXISTS (SELECT FROM knowledge_live_documents doc
                                  WHERE doc.file_path=e.source_path AND doc.owner_id=e.owner_id
                                    AND {self._access("doc.")})
                    GROUP BY e.owner_id, lower(e.target_topic)
                    ORDER BY weight DESC, e.owner_id, target LIMIT %s
                )
                SELECT d.owner_id, d.file_path, d.doc_type, d.title, d.description, d.tags,
                       d.content, d.parent_content, e.weight AS edge_weight,
                       e.target AS graph_target, e.sources AS graph_sources
                FROM edges e JOIN knowledge_live_documents d ON d.owner_id=e.owner_id
                WHERE d.chunk_index=0 AND {self._access()}
                  AND d.file_path NOT LIKE 'baselines/%%'
                  AND d.file_path NOT LIKE 'baseline-drafts/%%'
                  AND (lower(d.title)=e.target OR
                       right(lower(d.file_path), length(e.target)+4)='/' || e.target || '.md')
                ORDER BY e.weight DESC, d.owner_id, d.file_path, e.target
                LIMIT %s
            """, ([key[0] for key in seeds], [key[1] for key in seeds], owner_id, limit, owner_id, limit))
            columns = [col[0] for col in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]

    def increment_citation_count(self, file_paths: List[DocumentKey]) -> None:
        """RAG 검색 결과로 인용된 문서들의 인용 횟수를 1 증가시킵니다."""
        if self.owner_only or not file_paths:
            return
            
        import datetime
        
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        owner_id = self._get_owner_id()
        
        # Viewer-scoped counters must never charge an unrelated same-path note
        # or write into another user's namespace.
        paths = [key if isinstance(key, str) else key[1] for key in file_paths
                 if isinstance(key, str) or key[0] == owner_id]
        if not paths:
            return
        # Collapse duplicates while preserving one increment per input occurrence.
        # A stable row order also prevents opposite lock acquisition orders.
        with self.db_manager.cursor() as cur:
            cur.execute("""
                INSERT INTO knowledge_citations (file_path, citation_count, last_cited_at, owner_id)
                SELECT path, count(*)::int, %s::timestamptz, %s
                FROM unnest(%s::text[]) AS paths(path)
                GROUP BY path ORDER BY path
                ON CONFLICT (owner_id, file_path) DO UPDATE SET
                    citation_count = knowledge_citations.citation_count + EXCLUDED.citation_count,
                    last_cited_at = EXCLUDED.last_cited_at
            """, (now, owner_id, paths))
