"""Owner-scoped vector search for the document browser, independent of keyword ranking."""

from math import isfinite

from pgvector import Vector
from psycopg.rows import dict_row

from src.core.config import SIMILARITY_THRESHOLD

LIMIT = 10
_CHUNKS = 4 * LIMIT

# Preserve the bare cosine distance ORDER BY/LIMIT for the HNSW index.
# Break ties and deduplicate only the bounded batch. A section's best chunk
# can be well past the first chunk of the document.
_NEAREST = """
    WITH nearest AS MATERIALIZED (
        SELECT d.id, d.file_path, d.chunk_index, d.embedding <=> %(vector)b AS distance
        FROM knowledge_live_documents d
        WHERE d.owner_id=%(owner)s AND d.embedding IS NOT NULL
          AND (d.file_path LIKE 'qa/%%' OR d.file_path LIKE 'topics/%%')
          AND starts_with(d.file_path,%(prefix)s)
          AND d.file_path <> ALL(%(seen)s::text[])
          AND (d.chunk_index=0 OR d.content_hash=(
              SELECT h.content_hash FROM knowledge_documents h
              WHERE h.owner_id=d.owner_id AND h.file_path=d.file_path AND h.chunk_index=0
          ))
        ORDER BY distance LIMIT %(chunks)s
    )
    SELECT id, file_path, 1-distance AS score
    FROM nearest ORDER BY distance, file_path, chunk_index
"""

# Read only the winning excerpts. Check the owner's live revision again and
# take the document title and metadata from the catalog or its index header.
_DOCUMENTS = """
    SELECT h.file_path AS path, coalesce(l.title,h.title) AS title,
           coalesce(l.metadata,h.raw_frontmatter) AS metadata, h.content_hash,
           l.opened_at, coalesce(l.updated_at,h.updated_at) AS updated_at,
           NULL::int AS shared_id, coalesce(j.status,'ready') AS index_status,
           coalesce(nullif(d.content,''),d.parent_content) AS preview,
           d.chunk_index AS matched_chunk_index, hit.score AS vector_similarity
    FROM unnest(%(ids)s::int[],%(scores)s::float8[]) AS hit(id,score)
    JOIN knowledge_live_documents d ON d.id=hit.id AND d.owner_id=%(owner)s
    JOIN knowledge_documents h ON h.owner_id=d.owner_id AND h.file_path=d.file_path
         AND h.chunk_index=0 AND h.content_hash=d.content_hash
    LEFT JOIN knowledge_library_documents l ON l.owner_id=h.owner_id AND l.file_path=h.file_path
    LEFT JOIN knowledge_indexing_jobs j ON j.owner_id=h.owner_id AND j.file_path=h.file_path
    ORDER BY hit.score DESC,h.file_path
"""


def _winners(cur, owner, section, vector):
    prefix = "" if section == "all" else section + "/"
    best = {}
    # A long document can occupy the entire nearest-neighbor batch. Exclude
    # already selected paths and ask for more only in that case. Every full
    # pass adds at least one distinct document, so there are at most 10 passes.
    while len(best) < LIMIT:
        params = dict(owner=owner, prefix=prefix, vector=vector, chunks=_CHUNKS, seen=list(best))
        cur.execute(_NEAREST, params, prepare=False)
        batch = cur.fetchall()
        for chunk_id, path, score in batch:
            if not isfinite(score) or score < SIMILARITY_THRESHOLD:
                return best
            best.setdefault(path, (chunk_id, score))
            if len(best) == LIMIT:
                break
        if len(batch) < _CHUNKS:
            break
    return best


def documents(ws, section, embedding):
    with ws.db.transaction() as cur:
        # A reindex between candidate selection and preview loading must
        # never attach the old score to a newer revision of the same note.
        cur.execute("""
            SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY;
            SET LOCAL hnsw.ef_search = 100;
            SET LOCAL hnsw.iterative_scan = strict_order
        """)
        hits = _winners(cur, ws.owner, section, Vector(embedding))
        if not hits:
            return []
        ids, scores = zip(*hits.values())
        cur.row_factory = dict_row
        cur.execute(_DOCUMENTS, dict(owner=ws.owner, ids=list(ids), scores=list(scores)))
        return cur.fetchall()
