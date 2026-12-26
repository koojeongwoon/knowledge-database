-- Read-only impact report for a Knowledge schema at version 29 or later.
-- Run in psql with the same search_path as Knowledge. Only aggregate counts leave the DB.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '30s';
SET LOCAL lock_timeout = '2s';

SELECT max(version) AS installed_schema FROM knowledge_schema_migrations;

SELECT count(*) AS indexed_documents,
       count(*) FILTER (WHERE owner_id = 'SYSTEM') AS legacy_system_documents,
       count(*) FILTER (WHERE file_path LIKE 'qa/%' AND visibility='public') AS public_journals,
       count(*) FILTER (WHERE file_path LIKE 'topics/%'
                         AND COALESCE(raw_frontmatter->>'visibility','') NOT IN ('public','private'))
           AS unspecified_topics,
       count(*) FILTER (WHERE visibility='public' AND (
           owner_id='SYSTEM' OR file_path NOT LIKE 'topics/%' OR
           raw_frontmatter->>'visibility' IS DISTINCT FROM 'public'))
           AS hidden_from_shared_search
FROM knowledge_documents WHERE chunk_index=0;

SELECT status, count(*) AS jobs FROM knowledge_indexing_jobs GROUP BY status ORDER BY status;

SELECT status, count(*) AS drafts FROM knowledge_baseline_drafts GROUP BY status ORDER BY status;
SELECT status, count(*) AS releases FROM knowledge_baseline_releases GROUP BY status ORDER BY status;
SELECT count(*) AS snapshot_chunks,
       count(DISTINCT release_id) AS releases_with_chunks,
       pg_total_relation_size('knowledge_baseline_documents') AS bytes_before_index_rebuild
FROM knowledge_baseline_documents;
ROLLBACK;
