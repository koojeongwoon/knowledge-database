"""Migration 34. Ordered seeks for catalog, unprojected notes and shared topics."""


def create_catalog_indexes(cur):
    # A single ascending row comparison seeks directly into a timestamp tie.
    # Match DESC NULLS FIRST for nullable timestamps on older chunk rows.
    cur.execute("""
        CREATE FUNCTION knowledge_catalog_time(t timestamptz) RETURNS bigint
        LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT coalesce((-1000000 * extract(epoch FROM t AT TIME ZONE 'UTC'))::bigint,
                            '-9223372036854775808'::bigint)
        $$
    """)
    cur.execute("""
        CREATE INDEX knowledge_library_active_page ON knowledge_library_documents
        (owner_id, knowledge_catalog_time(updated_at), file_path) WHERE archived_at IS NULL
    """)
    cur.execute("""
        CREATE INDEX knowledge_library_archive_page ON knowledge_library_documents
        (owner_id, knowledge_catalog_time(updated_at), file_path) WHERE archived_at IS NOT NULL
    """)
    cur.execute("""
        CREATE INDEX knowledge_legacy_page ON knowledge_documents
        (owner_id, knowledge_catalog_time(updated_at), file_path)
        WHERE chunk_index=0 AND (file_path LIKE 'qa/%' OR file_path LIKE 'topics/%')
    """)
    cur.execute("""
        CREATE INDEX knowledge_shared_page ON knowledge_documents
        (knowledge_catalog_time(updated_at), file_path, id)
        WHERE chunk_index=0 AND visibility='public' AND file_path LIKE 'topics/%'
          AND owner_id <> 'SYSTEM' AND coalesce(raw_frontmatter->>'visibility','')='public'
    """)
    # Title hits outrank body hits. Keep that search independent of large bodies.
    cur.execute("""
        CREATE INDEX knowledge_library_title_trgm ON knowledge_library_documents
        USING gin(lower(title) gin_trgm_ops)
    """)
    cur.execute("""
        CREATE INDEX knowledge_legacy_title_trgm ON knowledge_documents
        USING gin(lower(title) gin_trgm_ops) WHERE chunk_index=0
    """)
