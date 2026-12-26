import json
import re
from typing import Any

from src.retrieval.domain.model import RankFusion
from src.retrieval.domain.policy import RetrievalPolicy


class BaselineSearchRepository:
    def __init__(self, db_manager, owner_id: str, release_id: str):
        self.db_manager = db_manager
        self.owner_id = owner_id
        self.release_id = release_id

    def _release_exists(self) -> bool:
        with self.db_manager.cursor() as cur:
            cur.execute(
                """
                SELECT manifest_hash FROM knowledge_baseline_releases
                WHERE owner_id = %s AND release_id = %s AND status = 'confirmed'
            """,
                (self.owner_id, self.release_id),
            )
            row = cur.fetchone()
            self.manifest_hash = row[0] if row else None
            return row is not None

    def similarity_search(self, embedding: list[float], limit: int) -> list[dict[str, Any]]:
        vector = "[" + ",".join(map(str, embedding)) + "]"
        with self.db_manager.cursor() as cur:
            cur.execute(
                """
                SELECT file_path, snapshot_path, content_hash, chunk_index, doc_type, title, description,
                       tags, content, parent_content, raw_frontmatter,
                       (1 - (embedding <=> %s)) AS similarity
                FROM knowledge_baseline_documents
                WHERE owner_id = %s AND release_id = %s AND embedding IS NOT NULL
                ORDER BY embedding <=> %s ASC
                LIMIT %s
            """,
                (vector, self.owner_id, self.release_id, vector, limit),
            )
            columns = [column[0] for column in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]

    def keyword_search(self, query: str, limit: int) -> list[dict[str, Any]]:
        words = [word for word in re.findall(r"\w+", query, re.UNICODE) if len(word) > 1]
        if not words:
            return []
        search_query = " OR ".join(words)
        tsquery = " | ".join(words)
        with self.db_manager.cursor() as cur:
            sql_bm25 = """
                SELECT file_path, snapshot_path, content_hash, chunk_index, doc_type, title, description,
                       tags, content, parent_content, raw_frontmatter,
                       paradedb.score(id) AS rank
                FROM knowledge_baseline_documents
                WHERE id @@@ paradedb.parse(%s)
                  AND owner_id = %s AND release_id = %s
                ORDER BY rank DESC
                LIMIT %s
            """
            try:
                cur.execute(sql_bm25, (search_query, self.owner_id, self.release_id, limit))
            except Exception:
                sql_fallback = """
                    SELECT file_path, snapshot_path, content_hash, chunk_index, doc_type, title, description,
                           tags, content, parent_content, raw_frontmatter,
                           ts_rank(
                               to_tsvector('simple', coalesce(content, '') || ' ' || coalesce(title, '')),
                               to_tsquery('simple', %s)
                           ) AS rank
                    FROM knowledge_baseline_documents
                    WHERE owner_id = %s AND release_id = %s
                      AND to_tsvector('simple', coalesce(content, '') || ' ' || coalesce(title, ''))
                          @@ to_tsquery('simple', %s)
                    ORDER BY rank DESC
                    LIMIT %s
                """
                cur.execute(sql_fallback, (tsquery, self.owner_id, self.release_id, tsquery, limit))

            columns = [column[0] for column in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]


class BaselineSearcher:
    def __init__(self, db_manager, embedding_service, owner_id: str):
        self.db_manager = db_manager
        self.embedding_service = embedding_service
        self.keyword_only = False
        self.owner_id = owner_id

    def search(self, query: str, release_id: str, limit: int = 5) -> list[dict[str, Any]]:
        if not query.strip():
            raise ValueError("검색어를 입력하세요.")
        repository = BaselineSearchRepository(self.db_manager, self.owner_id, release_id)
        if not repository._release_exists():
            raise ValueError("사용할 수 있는 확정 기준본을 찾지 못했습니다.")
        candidate_limit = max(limit * 4, 20)
        self.keyword_only = self.embedding_service is None
        try:
            embedding = None if self.keyword_only else self.embedding_service.embed_text(query)
        except Exception:
            # An unavailable model doesn't invalidate the release's lexical index.
            self.keyword_only = True
            embedding = None
        vector = repository.similarity_search(embedding, candidate_limit) if embedding is not None else []
        keyword = repository.keyword_search(query, candidate_limit)
        policy = RetrievalPolicy()
        vector = [item for item in vector if (item.get("similarity") or 0) >= policy.similarity_threshold]
        keyword = [item for item in keyword if (item.get("rank") or 0) >= policy.lexical_rank_threshold]
        fused = RankFusion.rrf_fusion(vector, keyword)
        best_match = {item["file_path"]: item for item in reversed(keyword)}
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for document in fused:
            path = document["file_path"]
            if path in seen:
                continue
            seen.add(path)
            if path in best_match:
                # Fusion ranks files. Prefer the passage that actually matched the query.
                document = {**document, **best_match[path]}
            raw_frontmatter = document.get("raw_frontmatter")
            if isinstance(raw_frontmatter, str):
                raw_frontmatter = json.loads(raw_frontmatter)
            results.append(
                {
                    "file_path": document["snapshot_path"],
                    "source_path": path,
                    "release_id": release_id,
                    "manifest_sha256": repository.manifest_hash,
                    "sha256": document["content_hash"],
                    "chunk_index": document["chunk_index"],
                    "doc_type": f"{document['doc_type']} (Baseline)",
                    "title": document["title"],
                    "description": document.get("description", ""),
                    "tags": document.get("tags", []),
                    "content": document.get("parent_content", document["content"]),
                    "similarity": document.get("vector_similarity", 0.0),
                    "vector_similarity": document.get("vector_similarity", 0.0),
                    "lexical_rank": document.get("lexical_rank", 0.0),
                    "rrf_score": document.get("rrf_score", 0.0),
                    "raw_frontmatter": raw_frontmatter,
                    "retrieval_kind": "baseline",
                }
            )
            if len(results) >= limit:
                break
        return results
