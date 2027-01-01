from dataclasses import dataclass
from typing import Callable, Iterable

from src.core.config import EMBEDDING_DIM
from src.core.database.catalog_indexes import create_catalog_indexes


MigrationOperation = Callable[[object], None]


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: MigrationOperation


def _create_core_schema(cur) -> None:
    dimension = int(EMBEDDING_DIM)
    if dimension <= 0:
        raise ValueError("EMBEDDING_DIM은 양수여야 합니다.")

    cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS knowledge_documents (
            id SERIAL PRIMARY KEY,
            file_path VARCHAR(512) NOT NULL,
            chunk_index INT NOT NULL DEFAULT 0,
            doc_type VARCHAR(50) NOT NULL,
            title VARCHAR(256) NOT NULL,
            description TEXT,
            tags TEXT[],
            content TEXT NOT NULL,
            parent_content TEXT NOT NULL,
            raw_frontmatter JSONB,
            content_hash VARCHAR(64) NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            embedding VECTOR({dimension}),
            owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM',
            visibility VARCHAR(20) NOT NULL DEFAULT 'public',
            CONSTRAINT uq_owner_file_chunk UNIQUE (owner_id, file_path, chunk_index)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_edges (
            id SERIAL PRIMARY KEY,
            source_path VARCHAR(512) NOT NULL,
            target_topic VARCHAR(256) NOT NULL,
            weight REAL NOT NULL DEFAULT 1.0,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM',
            visibility VARCHAR(20) NOT NULL DEFAULT 'public',
            CONSTRAINT uq_owner_edge UNIQUE (owner_id, source_path, target_topic)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_citations (
            file_path VARCHAR(512) NOT NULL,
            citation_count INT NOT NULL DEFAULT 0,
            last_cited_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM',
            PRIMARY KEY (owner_id, file_path)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_topics (
            topic_name VARCHAR(256) NOT NULL,
            category VARCHAR(100) NOT NULL,
            file_path VARCHAR(512) NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM',
            PRIMARY KEY (owner_id, topic_name)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_audit_logs (
            id SERIAL PRIMARY KEY,
            timestamp TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            user_id VARCHAR(50),
            action VARCHAR(100),
            status VARCHAR(50),
            payload JSONB
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_users (
            user_id VARCHAR(50) PRIMARY KEY,
            sub_val VARCHAR(100) UNIQUE NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_api_keys (
            api_key_hash VARCHAR(255) PRIMARY KEY,
            key_id VARCHAR(36) UNIQUE,
            user_id VARCHAR(50) NOT NULL REFERENCES knowledge_users(user_id) ON DELETE CASCADE,
            key_name VARCHAR(100),
            key_prefix VARCHAR(32),
            expires_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
    """)


def _upgrade_legacy_multitenancy(cur) -> None:
    statements = (
        "ALTER TABLE knowledge_api_keys ADD COLUMN IF NOT EXISTS key_id VARCHAR(36) UNIQUE;",
        "ALTER TABLE knowledge_api_keys ADD COLUMN IF NOT EXISTS key_prefix VARCHAR(32);",
        "ALTER TABLE knowledge_documents ADD COLUMN IF NOT EXISTS owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM';",
        "ALTER TABLE knowledge_documents ADD COLUMN IF NOT EXISTS visibility VARCHAR(20) NOT NULL DEFAULT 'public';",
        "ALTER TABLE knowledge_edges ADD COLUMN IF NOT EXISTS owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM';",
        "ALTER TABLE knowledge_edges ADD COLUMN IF NOT EXISTS visibility VARCHAR(20) NOT NULL DEFAULT 'public';",
        "ALTER TABLE knowledge_edges ADD COLUMN IF NOT EXISTS weight REAL NOT NULL DEFAULT 1.0;",
        "ALTER TABLE knowledge_topics ADD COLUMN IF NOT EXISTS owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM';",
        "ALTER TABLE knowledge_citations ADD COLUMN IF NOT EXISTS owner_id VARCHAR(50) NOT NULL DEFAULT 'SYSTEM';",
        "ALTER TABLE knowledge_documents DROP CONSTRAINT IF EXISTS uq_file_chunk;",
        "ALTER TABLE knowledge_documents DROP CONSTRAINT IF EXISTS uq_owner_file_chunk;",
        "ALTER TABLE knowledge_documents ADD CONSTRAINT uq_owner_file_chunk UNIQUE (owner_id, file_path, chunk_index);",
        "ALTER TABLE knowledge_edges DROP CONSTRAINT IF EXISTS uq_edge;",
        "ALTER TABLE knowledge_edges DROP CONSTRAINT IF EXISTS uq_owner_edge;",
        "ALTER TABLE knowledge_edges ADD CONSTRAINT uq_owner_edge UNIQUE (owner_id, source_path, target_topic);",
        "ALTER TABLE knowledge_topics DROP CONSTRAINT IF EXISTS knowledge_topics_pkey;",
        "ALTER TABLE knowledge_topics ADD PRIMARY KEY (owner_id, topic_name);",
        "ALTER TABLE knowledge_citations DROP CONSTRAINT IF EXISTS knowledge_citations_pkey;",
        "ALTER TABLE knowledge_citations ADD PRIMARY KEY (owner_id, file_path);",
    )
    for statement in statements:
        cur.execute(statement)


def _create_indexing_jobs(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_indexing_jobs (
            id BIGSERIAL PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            file_path VARCHAR(512) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            attempts INT NOT NULL DEFAULT 0,
            last_error TEXT,
            next_retry_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_owner_indexing_job UNIQUE (owner_id, file_path)
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_indexing_jobs_retry_idx
        ON knowledge_indexing_jobs (owner_id, status, next_retry_at);
    """)


def _create_user_settings(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_user_settings (
            owner_id VARCHAR(50) PRIMARY KEY,
            storage_type VARCHAR(20) NOT NULL DEFAULT 's3',
            s3_endpoint_url TEXT,
            s3_bucket_name TEXT,
            s3_access_key_id_encrypted TEXT,
            s3_secret_access_key_encrypted TEXT,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)


def _create_search_indexes(cur) -> None:
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_documents_embedding_idx
        ON knowledge_documents USING hnsw (embedding vector_cosine_ops);
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_documents_fts_idx
        ON knowledge_documents USING gin (
            to_tsvector('simple', coalesce(content, '') || ' ' || coalesce(title, ''))
        );
    """)


def _require_remote_user_storage(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_user_settings
        ALTER COLUMN storage_type SET DEFAULT 'r2';
    """)


def _default_to_s3_storage(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_user_settings
        ALTER COLUMN storage_type SET DEFAULT 's3';
    """)


def _create_search_feedback(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_search_events (
            search_id UUID PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            query_text TEXT NOT NULL,
            query_hash CHAR(64) NOT NULL,
            returned_results JSONB NOT NULL DEFAULT '[]'::jsonb,
            result_count INT NOT NULL DEFAULT 0,
            pipeline_version VARCHAR(100) NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_search_events_owner_created_idx
        ON knowledge_search_events (owner_id, created_at DESC);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_search_feedback (
            id BIGSERIAL PRIMARY KEY,
            search_id UUID NOT NULL REFERENCES knowledge_search_events(search_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            relevant_paths TEXT[] NOT NULL DEFAULT '{}',
            irrelevant_paths TEXT[] NOT NULL DEFAULT '{}',
            expected_no_answer BOOLEAN NOT NULL DEFAULT FALSE,
            missing_answer_path TEXT,
            notes TEXT,
            labeled_by VARCHAR(50) NOT NULL,
            labeled_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_owner_search_feedback UNIQUE (owner_id, search_id),
            CONSTRAINT ck_feedback_no_answer CHECK (
                NOT expected_no_answer OR cardinality(relevant_paths) = 0
            )
        );
    """)


def _extend_search_feedback_labels(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_search_feedback
        ADD COLUMN IF NOT EXISTS partially_relevant_paths TEXT[] NOT NULL DEFAULT '{}',
        ADD COLUMN IF NOT EXISTS satisfaction VARCHAR(20),
        ADD COLUMN IF NOT EXISTS failure_reasons TEXT[] NOT NULL DEFAULT '{}';
    """)
    cur.execute("""
        ALTER TABLE knowledge_search_feedback
        DROP CONSTRAINT IF EXISTS ck_feedback_satisfaction;
    """)
    cur.execute("""
        ALTER TABLE knowledge_search_feedback
        ADD CONSTRAINT ck_feedback_satisfaction CHECK (
            satisfaction IS NULL OR satisfaction IN ('satisfied', 'partial', 'dissatisfied')
        );
    """)


def _create_search_feedback_telemetry(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_search_events
        ADD COLUMN IF NOT EXISTS ranking_config_version VARCHAR(100) NOT NULL DEFAULT 'retrieval-v1',
        ADD COLUMN IF NOT EXISTS ontology_version VARCHAR(100) NOT NULL DEFAULT 'none',
        ADD COLUMN IF NOT EXISTS query_intent_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
        ADD COLUMN IF NOT EXISTS candidate_count INT NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS trace_sampled BOOLEAN NOT NULL DEFAULT TRUE,
        ADD COLUMN IF NOT EXISTS reformulated_from_search_id UUID REFERENCES knowledge_search_events(search_id);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_search_candidates (
            id BIGSERIAL PRIMARY KEY,
            search_id UUID NOT NULL REFERENCES knowledge_search_events(search_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            file_path TEXT NOT NULL,
            chunk_index INT,
            retrieval_sources TEXT[] NOT NULL DEFAULT '{}',
            retrieval_kind VARCHAR(20) NOT NULL DEFAULT 'direct',
            vector_score REAL NOT NULL DEFAULT 0,
            lexical_score REAL NOT NULL DEFAULT 0,
            rrf_score REAL NOT NULL DEFAULT 0,
            reranker_score REAL,
            pre_rule_rank INT,
            final_rank INT,
            exposed BOOLEAN NOT NULL DEFAULT FALSE,
            matched_concept_ids TEXT[] NOT NULL DEFAULT '{}',
            relation_path JSONB NOT NULL DEFAULT '[]'::jsonb,
            applied_rule_ids TEXT[] NOT NULL DEFAULT '{}',
            decision VARCHAR(20) NOT NULL DEFAULT 'include',
            decision_reasons TEXT[] NOT NULL DEFAULT '{}',
            score_components JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT ck_search_candidate_decision CHECK (
                decision IN ('include', 'boost', 'demote', 'exclude')
            )
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_search_candidates_owner_search_idx
        ON knowledge_search_candidates (owner_id, search_id);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_search_result_feedback (
            id BIGSERIAL PRIMARY KEY,
            search_id UUID NOT NULL REFERENCES knowledge_search_events(search_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            file_path TEXT NOT NULL,
            relevance_grade SMALLINT NOT NULL,
            issue_reasons TEXT[] NOT NULL DEFAULT '{}',
            preferred_replacement_path TEXT,
            relation_helpful BOOLEAN,
            notes TEXT,
            labeled_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_search_result_feedback UNIQUE (owner_id, search_id, file_path),
            CONSTRAINT ck_search_result_relevance_grade CHECK (relevance_grade BETWEEN 0 AND 3)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_search_behavior_events (
            id BIGSERIAL PRIMARY KEY,
            search_id UUID NOT NULL REFERENCES knowledge_search_events(search_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            file_path TEXT,
            action VARCHAR(30) NOT NULL,
            position INT,
            occurred_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT ck_search_behavior_action CHECK (
                action IN ('open', 'copy', 'cite', 'follow_graph', 'reformulate', 'abandon')
            )
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_search_behavior_owner_search_idx
        ON knowledge_search_behavior_events (owner_id, search_id, occurred_at);
    """)


def _create_learning_sessions(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_learning_sessions (
            session_id UUID PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            client_request_id VARCHAR(100),
            topic VARCHAR(300) NOT NULL,
            requested_scope VARCHAR(20) NOT NULL,
            effective_scope VARCHAR(20) NOT NULL,
            goal VARCHAR(500) NOT NULL,
            level VARCHAR(20) NOT NULL,
            duration_minutes INT NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'active',
            plan_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
            completion_summary TEXT,
            started_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at TIMESTAMP WITH TIME ZONE,
            CONSTRAINT uq_learning_session_request UNIQUE (owner_id, client_request_id),
            CONSTRAINT ck_learning_requested_scope CHECK (requested_scope IN ('inbox', 'knowledge', 'combined')),
            CONSTRAINT ck_learning_effective_scope CHECK (effective_scope IN ('none', 'inbox', 'knowledge', 'combined')),
            CONSTRAINT ck_learning_level CHECK (level IN ('beginner', 'practical', 'advanced')),
            CONSTRAINT ck_learning_duration CHECK (duration_minutes BETWEEN 5 AND 120),
            CONSTRAINT ck_learning_session_status CHECK (status IN ('active', 'completed'))
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_learning_sessions_owner_updated_idx
        ON knowledge_learning_sessions (owner_id, status, updated_at DESC);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_learning_questions (
            question_id UUID PRIMARY KEY,
            session_id UUID NOT NULL REFERENCES knowledge_learning_sessions(session_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            sequence_no INT NOT NULL,
            question_type VARCHAR(30) NOT NULL,
            prompt TEXT NOT NULL,
            evidence_refs TEXT[] NOT NULL DEFAULT '{}',
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_learning_question_sequence UNIQUE (session_id, sequence_no),
            CONSTRAINT ck_learning_question_sequence CHECK (sequence_no > 0)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_learning_attempts (
            attempt_id UUID PRIMARY KEY,
            session_id UUID NOT NULL REFERENCES knowledge_learning_sessions(session_id) ON DELETE CASCADE,
            question_id UUID NOT NULL REFERENCES knowledge_learning_questions(question_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            client_request_id VARCHAR(100),
            answer TEXT NOT NULL,
            assessment VARCHAR(20) NOT NULL,
            confidence VARCHAR(20) NOT NULL,
            missing_concepts TEXT[] NOT NULL DEFAULT '{}',
            misconceptions TEXT[] NOT NULL DEFAULT '{}',
            evidence_refs TEXT[] NOT NULL DEFAULT '{}',
            feedback_plan JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_learning_attempt_request UNIQUE (owner_id, client_request_id),
            CONSTRAINT ck_learning_attempt_assessment CHECK (
                assessment IN ('mastered', 'partial', 'misconception', 'unknown', 'unverifiable')
            ),
            CONSTRAINT ck_learning_attempt_confidence CHECK (confidence IN ('low', 'medium', 'high'))
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_learning_attempts_session_idx
        ON knowledge_learning_attempts (owner_id, session_id, created_at);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_learning_sources (
            session_id UUID NOT NULL REFERENCES knowledge_learning_sessions(session_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            source_type VARCHAR(20) NOT NULL,
            source_ref TEXT NOT NULL,
            relationship VARCHAR(20),
            snapshot_hash CHAR(64) NOT NULL,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (session_id, source_type, source_ref),
            CONSTRAINT ck_learning_source_type CHECK (source_type IN ('inbox', 'knowledge')),
            CONSTRAINT ck_learning_source_relationship CHECK (
                relationship IS NULL OR relationship IN ('confirm', 'extend', 'conflict', 'replace', 'unresolved')
            )
        );
    """)


def _create_learning_reviews(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_learning_reviews (
            review_id UUID PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            session_id UUID NOT NULL REFERENCES knowledge_learning_sessions(session_id) ON DELETE CASCADE,
            question_id UUID NOT NULL REFERENCES knowledge_learning_questions(question_id) ON DELETE CASCADE,
            source_attempt_id UUID NOT NULL REFERENCES knowledge_learning_attempts(attempt_id) ON DELETE CASCADE,
            topic VARCHAR(300) NOT NULL,
            prompt TEXT NOT NULL,
            evidence_refs TEXT[] NOT NULL DEFAULT '{}',
            review_priority VARCHAR(20) NOT NULL,
            interval_days INT NOT NULL,
            due_at TIMESTAMP WITH TIME ZONE NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'scheduled',
            review_count INT NOT NULL DEFAULT 0,
            last_reviewed_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_learning_review_question UNIQUE (owner_id, question_id),
            CONSTRAINT ck_learning_review_priority CHECK (
                review_priority IN ('low', 'medium', 'high', 'critical', 'blocked')
            ),
            CONSTRAINT ck_learning_review_interval CHECK (interval_days BETWEEN 1 AND 365),
            CONSTRAINT ck_learning_review_status CHECK (status IN ('scheduled', 'paused'))
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_learning_reviews_due_idx
        ON knowledge_learning_reviews (owner_id, status, due_at);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_learning_review_attempts (
            review_attempt_id UUID PRIMARY KEY,
            review_id UUID NOT NULL REFERENCES knowledge_learning_reviews(review_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            client_request_id VARCHAR(100),
            answer TEXT NOT NULL,
            assessment VARCHAR(20) NOT NULL,
            confidence VARCHAR(20) NOT NULL,
            feedback_plan JSONB NOT NULL DEFAULT '{}'::jsonb,
            previous_interval_days INT NOT NULL,
            next_interval_days INT NOT NULL,
            reviewed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_learning_review_attempt_request UNIQUE (owner_id, client_request_id),
            CONSTRAINT ck_learning_review_assessment CHECK (
                assessment IN ('mastered', 'partial', 'misconception', 'unknown', 'unverifiable')
            ),
            CONSTRAINT ck_learning_review_confidence CHECK (confidence IN ('low', 'medium', 'high')),
            CONSTRAINT ck_learning_review_previous_interval CHECK (previous_interval_days BETWEEN 1 AND 365),
            CONSTRAINT ck_learning_review_next_interval CHECK (next_interval_days BETWEEN 1 AND 365)
        );
    """)


def _add_learning_transfer_evidence(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_learning_questions
            ADD COLUMN IF NOT EXISTS learning_dimension VARCHAR(20) NOT NULL DEFAULT 'retrieval',
            ADD COLUMN IF NOT EXISTS transfer_level VARCHAR(20) NOT NULL DEFAULT 'none';
        ALTER TABLE knowledge_learning_attempts
            ADD COLUMN IF NOT EXISTS learning_dimension VARCHAR(20) NOT NULL DEFAULT 'retrieval',
            ADD COLUMN IF NOT EXISTS transfer_level VARCHAR(20) NOT NULL DEFAULT 'none',
            ADD COLUMN IF NOT EXISTS support_level VARCHAR(20) NOT NULL DEFAULT 'none',
            ADD COLUMN IF NOT EXISTS independent_success BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS calibration_signal VARCHAR(30) NOT NULL DEFAULT 'insufficient_evidence';
        ALTER TABLE knowledge_learning_reviews
            ADD COLUMN IF NOT EXISTS learning_dimension VARCHAR(20) NOT NULL DEFAULT 'transfer',
            ADD COLUMN IF NOT EXISTS transfer_level VARCHAR(20) NOT NULL DEFAULT 'near';
        ALTER TABLE knowledge_learning_review_attempts
            ADD COLUMN IF NOT EXISTS learning_dimension VARCHAR(20) NOT NULL DEFAULT 'transfer',
            ADD COLUMN IF NOT EXISTS transfer_level VARCHAR(20) NOT NULL DEFAULT 'near',
            ADD COLUMN IF NOT EXISTS support_level VARCHAR(20) NOT NULL DEFAULT 'none',
            ADD COLUMN IF NOT EXISTS independent_success BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS calibration_signal VARCHAR(30) NOT NULL DEFAULT 'insufficient_evidence';
    """)
    cur.execute("""
        ALTER TABLE knowledge_learning_questions
            DROP CONSTRAINT IF EXISTS ck_learning_question_dimension,
            DROP CONSTRAINT IF EXISTS ck_learning_question_transfer_level,
            ADD CONSTRAINT ck_learning_question_dimension
                CHECK (learning_dimension IN ('retrieval', 'comprehension', 'transfer')),
            ADD CONSTRAINT ck_learning_question_transfer_level
                CHECK (transfer_level IN ('none', 'near', 'far'));
        ALTER TABLE knowledge_learning_attempts
            DROP CONSTRAINT IF EXISTS ck_learning_attempt_dimension,
            DROP CONSTRAINT IF EXISTS ck_learning_attempt_transfer_level,
            DROP CONSTRAINT IF EXISTS ck_learning_attempt_support_level,
            DROP CONSTRAINT IF EXISTS ck_learning_attempt_calibration_signal,
            ADD CONSTRAINT ck_learning_attempt_dimension
                CHECK (learning_dimension IN ('retrieval', 'comprehension', 'transfer')),
            ADD CONSTRAINT ck_learning_attempt_transfer_level
                CHECK (transfer_level IN ('none', 'near', 'far')),
            ADD CONSTRAINT ck_learning_attempt_support_level
                CHECK (support_level IN ('none', 'light', 'substantial')),
            ADD CONSTRAINT ck_learning_attempt_calibration_signal
                CHECK (calibration_signal IN ('aligned', 'overconfident', 'underconfident', 'insufficient_evidence'));
        ALTER TABLE knowledge_learning_reviews
            DROP CONSTRAINT IF EXISTS ck_learning_review_dimension,
            DROP CONSTRAINT IF EXISTS ck_learning_review_transfer_level,
            ADD CONSTRAINT ck_learning_review_dimension CHECK (learning_dimension = 'transfer'),
            ADD CONSTRAINT ck_learning_review_transfer_level CHECK (transfer_level IN ('near', 'far'));
        ALTER TABLE knowledge_learning_review_attempts
            DROP CONSTRAINT IF EXISTS ck_learning_review_attempt_dimension,
            DROP CONSTRAINT IF EXISTS ck_learning_review_attempt_transfer_level,
            DROP CONSTRAINT IF EXISTS ck_learning_review_attempt_support_level,
            DROP CONSTRAINT IF EXISTS ck_learning_review_attempt_calibration_signal,
            ADD CONSTRAINT ck_learning_review_attempt_dimension CHECK (learning_dimension = 'transfer'),
            ADD CONSTRAINT ck_learning_review_attempt_transfer_level CHECK (transfer_level IN ('near', 'far')),
            ADD CONSTRAINT ck_learning_review_attempt_support_level
                CHECK (support_level IN ('none', 'light', 'substantial')),
            ADD CONSTRAINT ck_learning_review_attempt_calibration_signal
                CHECK (calibration_signal IN ('aligned', 'overconfident', 'underconfident', 'insufficient_evidence'));
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_learning_attempts_evidence_idx
        ON knowledge_learning_attempts (
            owner_id, learning_dimension, transfer_level, independent_success, created_at DESC
        );
    """)


def _create_learning_knowledge_candidates(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_learning_knowledge_candidates (
            candidate_id UUID PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            session_id UUID NOT NULL REFERENCES knowledge_learning_sessions(session_id) ON DELETE CASCADE,
            client_request_id VARCHAR(100),
            candidate_type VARCHAR(30) NOT NULL,
            title VARCHAR(300) NOT NULL,
            description TEXT NOT NULL,
            tags TEXT[] NOT NULL DEFAULT '{}',
            content TEXT NOT NULL,
            topic_name VARCHAR(256),
            topic_update_text TEXT,
            evidence_refs TEXT[] NOT NULL DEFAULT '{}',
            content_hash CHAR(64) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            approval_note TEXT,
            approved_at TIMESTAMP WITH TIME ZONE,
            rejected_at TIMESTAMP WITH TIME ZONE,
            committed_at TIMESTAMP WITH TIME ZONE,
            qa_file_path TEXT,
            topic_file_path TEXT,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_learning_candidate_request UNIQUE (owner_id, client_request_id),
            CONSTRAINT ck_learning_candidate_type CHECK (
                candidate_type IN ('learning_record', 'inbox_promotion', 'knowledge_correction', 'unresolved_question')
            ),
            CONSTRAINT ck_learning_candidate_status CHECK (
                status IN ('pending', 'approved', 'rejected', 'committing', 'committed')
            )
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_learning_candidates_owner_session_idx
        ON knowledge_learning_knowledge_candidates (owner_id, session_id, status, created_at);
    """)


def _create_ontology_schema(cur) -> None:
    """Create owner-scoped ontology storage without touching direct retrieval tables."""
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_ontology_concepts (
            owner_id VARCHAR(50) NOT NULL,
            concept_id VARCHAR(160) NOT NULL,
            canonical_name VARCHAR(300) NOT NULL,
            concept_kind VARCHAR(40) NOT NULL DEFAULT 'concept',
            description TEXT,
            status VARCHAR(20) NOT NULL DEFAULT 'approved',
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (owner_id, concept_id),
            CONSTRAINT ck_ontology_concept_status CHECK (
                status IN ('draft', 'approved', 'deprecated')
            )
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_ontology_concept_sources (
            owner_id VARCHAR(50) NOT NULL,
            concept_id VARCHAR(160) NOT NULL,
            source_path VARCHAR(512) NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (owner_id, concept_id, source_path),
            FOREIGN KEY (owner_id, concept_id)
                REFERENCES knowledge_ontology_concepts(owner_id, concept_id)
                ON DELETE CASCADE
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_ontology_concept_source_path_idx
        ON knowledge_ontology_concept_sources (owner_id, source_path);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_ontology_aliases (
            owner_id VARCHAR(50) NOT NULL,
            concept_id VARCHAR(160) NOT NULL,
            alias VARCHAR(300) NOT NULL,
            normalized_alias VARCHAR(300) NOT NULL,
            language VARCHAR(20),
            source_path VARCHAR(512) NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (owner_id, concept_id, normalized_alias),
            FOREIGN KEY (owner_id, concept_id)
                REFERENCES knowledge_ontology_concepts(owner_id, concept_id)
                ON DELETE CASCADE
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_ontology_alias_lookup_idx
        ON knowledge_ontology_aliases (owner_id, normalized_alias);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_ontology_relations (
            owner_id VARCHAR(50) NOT NULL,
            subject_concept_id VARCHAR(160) NOT NULL,
            predicate VARCHAR(40) NOT NULL,
            object_concept_id VARCHAR(160) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'approved',
            source_kind VARCHAR(20) NOT NULL DEFAULT 'explicit',
            source_path VARCHAR(512) NOT NULL,
            confidence REAL NOT NULL DEFAULT 1.0,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (owner_id, subject_concept_id, predicate, object_concept_id, source_path),
            FOREIGN KEY (owner_id, subject_concept_id)
                REFERENCES knowledge_ontology_concepts(owner_id, concept_id),
            FOREIGN KEY (owner_id, object_concept_id)
                REFERENCES knowledge_ontology_concepts(owner_id, concept_id),
            CONSTRAINT ck_ontology_relation_predicate CHECK (
                predicate IN (
                    'uses', 'depends_on', 'is_a', 'part_of', 'supersedes',
                    'contradicts', 'prohibits', 'requires', 'related_to'
                )
            ),
            CONSTRAINT ck_ontology_relation_status CHECK (
                status IN ('draft', 'approved', 'rejected', 'deprecated')
            ),
            CONSTRAINT ck_ontology_relation_source_kind CHECK (
                source_kind IN ('explicit', 'derived')
            ),
            CONSTRAINT ck_ontology_relation_confidence CHECK (
                confidence >= 0 AND confidence <= 1
            )
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_ontology_relation_subject_idx
        ON knowledge_ontology_relations (owner_id, subject_concept_id, predicate);
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_ontology_relation_object_idx
        ON knowledge_ontology_relations (owner_id, object_concept_id, predicate);
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_document_concepts (
            owner_id VARCHAR(50) NOT NULL,
            file_path VARCHAR(512) NOT NULL,
            concept_id VARCHAR(160) NOT NULL,
            source_kind VARCHAR(20) NOT NULL DEFAULT 'explicit',
            source_path VARCHAR(512) NOT NULL,
            confidence REAL NOT NULL DEFAULT 1.0,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (owner_id, file_path, concept_id),
            FOREIGN KEY (owner_id, concept_id)
                REFERENCES knowledge_ontology_concepts(owner_id, concept_id)
                ON DELETE CASCADE,
            CONSTRAINT ck_document_concept_source_kind CHECK (
                source_kind IN ('explicit', 'derived')
            ),
            CONSTRAINT ck_document_concept_confidence CHECK (
                confidence >= 0 AND confidence <= 1
            )
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_document_concepts_lookup_idx
        ON knowledge_document_concepts (owner_id, concept_id, file_path);
    """)


def _create_ontology_shadow_events(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_ontology_shadow_events (
            id BIGSERIAL PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            file_path VARCHAR(512) NOT NULL,
            status VARCHAR(20) NOT NULL,
            persisted BOOLEAN NOT NULL DEFAULT FALSE,
            concept_count INT NOT NULL DEFAULT 0,
            relation_count INT NOT NULL DEFAULT 0,
            document_concept_count INT NOT NULL DEFAULT 0,
            duration_ms REAL NOT NULL DEFAULT 0,
            error_type VARCHAR(160),
            error_message TEXT,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT ck_ontology_shadow_status CHECK (
                status IN ('observed', 'persisted', 'error')
            )
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_ontology_shadow_owner_created_idx
        ON knowledge_ontology_shadow_events (owner_id, created_at DESC);
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_ontology_shadow_owner_file_idx
        ON knowledge_ontology_shadow_events (owner_id, file_path, created_at DESC);
    """)


def _extend_ontology_relation_lifecycle(cur) -> None:
    """Prepare relation provenance and review lifecycle before automatic extraction."""
    cur.execute("""
        ALTER TABLE knowledge_ontology_relations
        ADD COLUMN IF NOT EXISTS relation_id BIGSERIAL,
        ADD COLUMN IF NOT EXISTS scope JSONB NOT NULL DEFAULT '{}'::jsonb,
        ADD COLUMN IF NOT EXISTS valid_from TIMESTAMP WITH TIME ZONE,
        ADD COLUMN IF NOT EXISTS valid_to TIMESTAMP WITH TIME ZONE,
        ADD COLUMN IF NOT EXISTS reviewed_by VARCHAR(50),
        ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMP WITH TIME ZONE,
        ADD COLUMN IF NOT EXISTS review_reason TEXT;
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS knowledge_ontology_relation_id_idx
        ON knowledge_ontology_relations (relation_id);
    """)
    cur.execute("""
        ALTER TABLE knowledge_ontology_relations
        DROP CONSTRAINT IF EXISTS ck_ontology_relation_status;
    """)
    cur.execute("""
        UPDATE knowledge_ontology_relations
        SET status = CASE status
            WHEN 'approved' THEN 'asserted'
            WHEN 'draft' THEN 'pending'
            WHEN 'deprecated' THEN 'revoked'
            ELSE status
        END;
    """)
    cur.execute("""
        ALTER TABLE knowledge_ontology_relations
        ALTER COLUMN status SET DEFAULT 'asserted',
        ADD CONSTRAINT ck_ontology_relation_status CHECK (
            status IN ('inferred', 'pending', 'asserted', 'rejected', 'stale', 'revoked')
        ),
        ADD CONSTRAINT ck_ontology_relation_validity CHECK (
            valid_from IS NULL OR valid_to IS NULL OR valid_from <= valid_to
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_ontology_relation_evidence (
            evidence_id BIGSERIAL PRIMARY KEY,
            relation_id BIGINT NOT NULL REFERENCES knowledge_ontology_relations(relation_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            source_path VARCHAR(512) NOT NULL,
            source_revision VARCHAR(128),
            evidence_text TEXT NOT NULL DEFAULT '',
            evidence_location JSONB NOT NULL DEFAULT '{}'::jsonb,
            evidence_hash CHAR(64) NOT NULL,
            confidence REAL NOT NULL DEFAULT 1.0,
            extractor_type VARCHAR(20) NOT NULL DEFAULT 'human',
            model_name VARCHAR(160),
            model_version VARCHAR(160),
            prompt_version VARCHAR(160),
            ontology_schema_version VARCHAR(100) NOT NULL DEFAULT 'ontology-v1',
            extracted_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_ontology_relation_evidence UNIQUE (
                relation_id, source_path, evidence_hash, extractor_type
            ),
            CONSTRAINT ck_ontology_evidence_confidence CHECK (
                confidence >= 0 AND confidence <= 1
            ),
            CONSTRAINT ck_ontology_evidence_extractor CHECK (
                extractor_type IN ('human', 'llm', 'rule')
            )
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_ontology_evidence_owner_source_idx
        ON knowledge_ontology_relation_evidence (owner_id, source_path);
    """)


def _extend_ontology_search_feedback(cur) -> None:
    """Collect explicit ontology labels before ontology affects retrieval."""
    cur.execute("""
        ALTER TABLE knowledge_search_feedback
        ADD COLUMN IF NOT EXISTS expected_relations JSONB NOT NULL DEFAULT '[]'::jsonb,
        ADD COLUMN IF NOT EXISTS expected_graph_paths JSONB NOT NULL DEFAULT '[]'::jsonb,
        ADD COLUMN IF NOT EXISTS forbidden_paths TEXT[] NOT NULL DEFAULT '{}',
        ADD COLUMN IF NOT EXISTS expected_rule_types TEXT[] NOT NULL DEFAULT '{}',
        ADD COLUMN IF NOT EXISTS ontology_notes TEXT;
    """)
    cur.execute("""
        ALTER TABLE knowledge_search_result_feedback
        ADD COLUMN IF NOT EXISTS ontology_context_grade SMALLINT,
        ADD COLUMN IF NOT EXISTS relation_path_correct BOOLEAN,
        ADD COLUMN IF NOT EXISTS rule_application_correct BOOLEAN;
    """)
    cur.execute("""
        ALTER TABLE knowledge_search_result_feedback
        DROP CONSTRAINT IF EXISTS ck_search_result_ontology_context_grade;
    """)
    cur.execute("""
        ALTER TABLE knowledge_search_result_feedback
        ADD CONSTRAINT ck_search_result_ontology_context_grade CHECK (
            ontology_context_grade IS NULL OR ontology_context_grade BETWEEN 0 AND 3
        );
    """)


def _create_knowledge_baselines(cur) -> None:
    """Create an owner-scoped immutable store kept outside live retrieval."""
    dimension = int(EMBEDDING_DIM)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_baseline_drafts (
            draft_id UUID PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            name VARCHAR(160) NOT NULL,
            version VARCHAR(80) NOT NULL,
            purpose TEXT NOT NULL,
            base_release_id UUID,
            source_paths TEXT[] NOT NULL,
            source_hashes JSONB NOT NULL,
            directory_path VARCHAR(512) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            confirmed_at TIMESTAMP WITH TIME ZONE,
            CONSTRAINT uq_baseline_draft_version UNIQUE (owner_id, name, version),
            CONSTRAINT ck_baseline_draft_status CHECK (status IN ('pending', 'confirmed', 'rejected'))
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_baseline_releases (
            release_id UUID PRIMARY KEY,
            owner_id VARCHAR(50) NOT NULL,
            name VARCHAR(160) NOT NULL,
            version VARCHAR(80) NOT NULL,
            purpose TEXT NOT NULL,
            base_release_id UUID REFERENCES knowledge_baseline_releases(release_id),
            directory_path VARCHAR(512) NOT NULL,
            manifest_hash CHAR(64) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'confirmed',
            confirmed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            retired_at TIMESTAMP WITH TIME ZONE,
            revoked_at TIMESTAMP WITH TIME ZONE,
            CONSTRAINT uq_baseline_release_version UNIQUE (owner_id, name, version),
            CONSTRAINT ck_baseline_release_status CHECK (status IN ('confirmed', 'retired', 'revoked'))
        );
    """)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS knowledge_baseline_documents (
            release_id UUID NOT NULL REFERENCES knowledge_baseline_releases(release_id) ON DELETE CASCADE,
            owner_id VARCHAR(50) NOT NULL,
            file_path VARCHAR(512) NOT NULL,
            snapshot_path VARCHAR(512) NOT NULL,
            chunk_index INT NOT NULL,
            doc_type VARCHAR(50) NOT NULL,
            title VARCHAR(256) NOT NULL,
            description TEXT,
            tags TEXT[],
            content TEXT NOT NULL,
            parent_content TEXT NOT NULL,
            raw_frontmatter JSONB,
            content_hash CHAR(64) NOT NULL,
            embedding VECTOR({dimension}),
            PRIMARY KEY (release_id, file_path, chunk_index)
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_baseline_documents_owner_release_idx
        ON knowledge_baseline_documents (owner_id, release_id);
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_baseline_documents_fts_idx
        ON knowledge_baseline_documents USING gin (
            to_tsvector('simple', coalesce(content, '') || ' ' || coalesce(title, ''))
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_baseline_documents_embedding_idx
        ON knowledge_baseline_documents USING hnsw (embedding vector_cosine_ops);
    """)


def _add_llm_auth_and_embedding_settings(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_user_settings
            ADD COLUMN IF NOT EXISTS llm_auth_type VARCHAR(32) NOT NULL DEFAULT 'api_key';
    """)
    cur.execute("""
        ALTER TABLE knowledge_user_settings
            DROP CONSTRAINT IF EXISTS ck_user_settings_llm_auth_type;
        ALTER TABLE knowledge_user_settings
            ADD CONSTRAINT ck_user_settings_llm_auth_type
                CHECK (llm_auth_type IN ('api_key', 'openai_oauth'));
    """)


def _add_llm_model_name_to_user_settings(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_user_settings
            ADD COLUMN IF NOT EXISTS llm_model_name VARCHAR(100) NOT NULL DEFAULT 'gpt-5.6-luna';
    """)


def _create_pg_search_bm25_indexes(cur) -> None:
    cur.execute("CREATE EXTENSION IF NOT EXISTS pg_search CASCADE;")
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_documents_bm25_idx
        ON knowledge_documents USING bm25 (id, title, content)
        WITH (key_field='id');
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_baseline_documents_bm25_idx
        ON knowledge_baseline_documents USING bm25 (release_id, file_path, title, content)
        WITH (key_field='release_id');
    """)


def _create_embedding_bindings(cur) -> None:
    cur.execute("""
        CREATE TABLE knowledge_embedding_bindings (
            owner_id VARCHAR(255) PRIMARY KEY,
            grant_id UUID NOT NULL, connection_id UUID NOT NULL,
            credential_version BIGINT NOT NULL CHECK (credential_version > 0),
            expires_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)


def _remove_embedding_bindings(cur) -> None:
    # Shared PostgreSQL preloads AGE even where its extension is not installed.
    # Its DROP hook fails on the absent ag_catalog schema. Retire the data while
    # retaining an empty, unused legacy table; no runtime code reads it.
    cur.execute('DELETE FROM knowledge_embedding_bindings')


def _clear_legacy_openai_oauth_token_columns(cur) -> None:
    cur.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'knowledge_user_settings'
                  AND column_name = 'openai_oauth_access_token_encrypted'
            ) THEN
                UPDATE knowledge_user_settings
                SET openai_oauth_access_token_encrypted = NULL,
                    openai_oauth_refresh_token_encrypted = NULL,
                    openai_oauth_expires_at = NULL;
            END IF;
        END $$;
    """)


def _clear_legacy_llm_api_key_columns(cur) -> None:
    # AGE is preloaded by the shared PostgreSQL image without an ag_catalog
    # schema in this database, which makes DROP COLUMN fail in its event hook.
    # Remove all values now; runtime code no longer selects or writes these
    # columns. Fresh databases never create them.
    cur.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'knowledge_user_settings'
                  AND column_name = 'openai_api_key_encrypted'
            ) THEN
                UPDATE knowledge_user_settings
                SET openai_api_key_encrypted = NULL;
            END IF;
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'knowledge_user_settings'
                  AND column_name = 'embedding_api_key_encrypted'
            ) THEN
                UPDATE knowledge_user_settings
                SET embedding_api_key_encrypted = NULL;
            END IF;
        END $$;
    """)


def _add_user_lifecycle_identity(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_users
        ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(100),
        ADD COLUMN IF NOT EXISTS email VARCHAR(255),
        ADD COLUMN IF NOT EXISTS name VARCHAR(255),
        ADD COLUMN IF NOT EXISTS lifecycle_status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
        ADD COLUMN IF NOT EXISTS user_version BIGINT NOT NULL DEFAULT 1;
    """)


def _add_iam_user_lifecycle_inbox(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_api_keys
        ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;
    """)
    cur.execute("""
        CREATE TABLE iam_user_lifecycle_states (
            tenant_id VARCHAR(100) NOT NULL,
            subject_id VARCHAR(255) NOT NULL,
            lifecycle_status VARCHAR(20) NOT NULL
                CHECK (lifecycle_status IN ('ACTIVE', 'BLOCKED', 'WITHDRAWN')),
            user_version BIGINT NOT NULL,
            last_event_id VARCHAR(100) NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id)
        );
    """)
    cur.execute("""
        CREATE TABLE iam_user_lifecycle_events (
            event_id VARCHAR(100) PRIMARY KEY,
            tenant_id VARCHAR(100) NOT NULL,
            subject_id VARCHAR(255) NOT NULL,
            user_version BIGINT NOT NULL,
            processed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("""
        CREATE TABLE iam_user_lifecycle_health (
            singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
            last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL
        );
    """)
    cur.execute("""
        INSERT INTO iam_user_lifecycle_health(singleton, last_seen_at)
        VALUES (TRUE, CURRENT_TIMESTAMP) ON CONFLICT (singleton) DO NOTHING;
    """)
    cur.execute("""
        ALTER TABLE knowledge_users
        DROP CONSTRAINT IF EXISTS knowledge_users_lifecycle_status_check;
    """)
    cur.execute("""
        ALTER TABLE knowledge_users
        ADD CONSTRAINT knowledge_users_lifecycle_status_check
        CHECK (lifecycle_status IN ('ACTIVE', 'BLOCKED', 'WITHDRAWN'));
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_users_tenant_subject
        ON knowledge_users (tenant_id, sub_val)
        WHERE tenant_id IS NOT NULL;
    """)


def _add_iam_user_service_access_inbox(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS iam_user_service_access_states (
            tenant_id VARCHAR(100) NOT NULL,
            subject_id VARCHAR(255) NOT NULL,
            client_id VARCHAR(255) NOT NULL,
            service_access_status VARCHAR(20) NOT NULL
                CHECK (service_access_status IN ('ACTIVE', 'DISABLED', 'WITHDRAWN')),
            access_version BIGINT NOT NULL,
            last_event_id VARCHAR(100) NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, subject_id, client_id)
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS iam_user_service_access_events (
            event_id VARCHAR(100) PRIMARY KEY,
            tenant_id VARCHAR(100) NOT NULL,
            subject_id VARCHAR(255) NOT NULL,
            client_id VARCHAR(255) NOT NULL,
            access_version BIGINT NOT NULL,
            processed_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS iam_user_service_access_health (
            singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
            last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL
        );
    """)
    cur.execute("""
        INSERT INTO iam_user_service_access_health(singleton, last_seen_at)
        VALUES (TRUE, CURRENT_TIMESTAMP) ON CONFLICT (singleton) DO NOTHING;
    """)


def _index_graph_lookup(cur) -> None:
    cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_documents_graph_title_idx
        ON knowledge_documents (LOWER(title)) WHERE chunk_index = 0;
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_documents_graph_path_idx
        ON knowledge_documents USING gin (LOWER(file_path) gin_trgm_ops)
        WHERE chunk_index = 0;
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_edges_source_path_idx
        ON knowledge_edges (source_path);
    """)


def _create_document_library(cur) -> None:
    cur.execute("ALTER TABLE knowledge_indexing_jobs ADD COLUMN IF NOT EXISTS claim_token uuid")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_write_requests (
            owner_id text NOT NULL, request_key text NOT NULL, fingerprint text NOT NULL,
            record_id uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            receipt jsonb, PRIMARY KEY(owner_id, request_key)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_library_documents (
            owner_id text NOT NULL, file_path text NOT NULL, title text NOT NULL,
            metadata jsonb NOT NULL, body text NOT NULL, content_hash text NOT NULL,
            wiki_links text[] NOT NULL DEFAULT '{}', comparable_hash text,
            updated_at timestamptz NOT NULL DEFAULT now(), opened_at timestamptz,
            archived_at timestamptz, PRIMARY KEY(owner_id, file_path)
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_library_recent
        ON knowledge_library_documents(owner_id, updated_at DESC)
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_note_versions (
            id bigserial PRIMARY KEY, owner_id text NOT NULL, file_path text NOT NULL,
            content_hash text NOT NULL, markdown text NOT NULL, reason text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_note_version_history
        ON knowledge_note_versions(owner_id, file_path, id DESC)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_behavior_document
        ON knowledge_search_behavior_events (owner_id, file_path, action, search_id)
    """)
    # Do not silently rewrite existing user files or reassign old SYSTEM records.
    cur.execute("""
        CREATE OR REPLACE VIEW knowledge_live_documents AS
        SELECT d.*, (d.visibility = 'public' AND d.file_path LIKE 'topics/%'
                      AND d.owner_id <> 'SYSTEM'
                      AND coalesce(d.raw_frontmatter->>'visibility','') = 'public') AS explicitly_public
        FROM knowledge_documents d
        WHERE NOT EXISTS (
            SELECT 1 FROM knowledge_library_documents l
            WHERE l.owner_id = d.owner_id AND l.file_path = d.file_path
              AND (l.archived_at IS NOT NULL OR l.content_hash <> d.content_hash)
        )
    """)
    cur.execute("""
        CREATE OR REPLACE VIEW knowledge_library_catalog AS
        SELECT owner_id, file_path, title, metadata, body, content_hash,
               updated_at, opened_at, archived_at, wiki_links, comparable_hash FROM knowledge_library_documents
        UNION ALL
        SELECT d.owner_id, d.file_path, coalesce(d.title,d.file_path), coalesce(d.raw_frontmatter, '{}'),
               d.parent_content, d.content_hash, d.updated_at, NULL, NULL, NULL, NULL
        FROM knowledge_documents d
        WHERE d.chunk_index=0 AND (d.file_path LIKE 'qa/%' OR d.file_path LIKE 'topics/%')
          AND NOT EXISTS (SELECT 1 FROM knowledge_library_documents l
                          WHERE l.owner_id=d.owner_id AND l.file_path=d.file_path)
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_review_decisions (
            owner_id text NOT NULL, kind text NOT NULL, item_key text NOT NULL,
            fingerprint text NOT NULL, decision text NOT NULL, note text NOT NULL DEFAULT '',
            updated_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(owner_id,kind,item_key)
        )
    """)


def _upgrade_baseline_management(cur) -> None:
    cur.execute("""
        ALTER TABLE knowledge_baseline_drafts DROP CONSTRAINT IF EXISTS uq_baseline_draft_version
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS knowledge_active_baseline_version
        ON knowledge_baseline_drafts(owner_id,name,version) WHERE status <> 'rejected'
    """)
    cur.execute("""
        ALTER TABLE knowledge_baseline_documents ADD COLUMN IF NOT EXISTS id bigserial
    """)
    cur.execute("""
        ALTER TABLE knowledge_baseline_drafts ADD COLUMN IF NOT EXISTS reviewed_sources jsonb
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_baseline_uses (
            id uuid PRIMARY KEY, owner_id text NOT NULL,
            release_id uuid NOT NULL REFERENCES knowledge_baseline_releases(release_id),
            project text NOT NULL, task text NOT NULL, tests text NOT NULL DEFAULT '',
            recorded_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    cur.execute("DROP INDEX IF EXISTS knowledge_baseline_documents_bm25_idx")
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS knowledge_baseline_document_id
        ON knowledge_baseline_documents(id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS knowledge_baseline_documents_bm25_idx
        ON knowledge_baseline_documents USING bm25 (id, file_path, title, content)
        WITH (key_field='id')
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_baseline_exports (
            id uuid PRIMARY KEY, owner_id text NOT NULL,
            release_id uuid NOT NULL REFERENCES knowledge_baseline_releases(release_id),
            destination text NOT NULL, document_paths text[] NOT NULL, digest text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)


def _index_catalog_search(cur) -> None:
    # An expression index avoids rewriting the vector table and its BM25 index.
    cur.execute("""
        CREATE FUNCTION knowledge_chunk_text(name text, path text, meta jsonb, body text)
        RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
            SELECT lower(name || ' ' || path || ' ' || coalesce(meta->>'tags','') ||
                ' ' || coalesce(meta->>'aliases','') || ' ' || coalesce(meta->>'description','') ||
                ' ' || coalesce(meta->>'conclusion','') || ' ' || coalesce(meta->>'conditions','') ||
                ' ' || body)
        $$
    """)
    cur.execute("""
        CREATE INDEX knowledge_chunk_search_trgm ON knowledge_documents USING gin(
            knowledge_chunk_text(title,file_path,raw_frontmatter,parent_content) gin_trgm_ops)
    """)
    cur.execute("""
        ALTER TABLE knowledge_library_documents ADD COLUMN search_text text
        GENERATED ALWAYS AS (knowledge_chunk_text(title,file_path,metadata,body)) STORED
    """)
    cur.execute("""
        CREATE INDEX knowledge_library_search_trgm
        ON knowledge_library_documents USING gin(search_text gin_trgm_ops)
    """)


def _create_mcp_tasks(cur) -> None:
    cur.execute("""
        CREATE TABLE knowledge_mcp_tasks (
            id uuid PRIMARY KEY,
            owner_id varchar(50) NOT NULL REFERENCES knowledge_users(user_id) ON DELETE CASCADE,
            user_version bigint NOT NULL,
            access_version bigint,
            tool varchar(128) NOT NULL,
            phase text NOT NULL
                CHECK (phase IN ('input_required','queued','running','completed','failed','cancelled')),
            sealed bytea CHECK (octet_length(sealed) <= 360000),
            input_key uuid,
            review_until timestamptz,
            repeatable boolean NOT NULL,
            attempts smallint NOT NULL DEFAULT 0,
            cancel_requested boolean NOT NULL DEFAULT false,
            lease uuid,
            lease_until timestamptz,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL,
            CHECK ((phase='input_required') = (input_key IS NOT NULL AND review_until IS NOT NULL)),
            CHECK ((phase='running') = (lease IS NOT NULL AND lease_until IS NOT NULL)),
            CHECK ((phase IN ('failed','cancelled')) = (sealed IS NULL))
        )
    """)
    cur.execute("CREATE INDEX knowledge_mcp_tasks_expiry ON knowledge_mcp_tasks(expires_at)")
    cur.execute("CREATE INDEX knowledge_mcp_tasks_owner ON knowledge_mcp_tasks(owner_id, phase)")
    cur.execute("CREATE INDEX knowledge_mcp_tasks_work ON knowledge_mcp_tasks(phase, updated_at)")


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "create_core_schema", _create_core_schema),
    Migration(2, "upgrade_legacy_multitenancy", _upgrade_legacy_multitenancy),
    Migration(3, "create_indexing_jobs", _create_indexing_jobs),
    Migration(4, "create_user_settings", _create_user_settings),
    Migration(5, "create_search_indexes", _create_search_indexes),
    Migration(6, "require_remote_user_storage", _require_remote_user_storage),
    Migration(7, "default_to_s3_storage", _default_to_s3_storage),
    Migration(8, "create_search_feedback", _create_search_feedback),
    Migration(9, "extend_search_feedback_labels", _extend_search_feedback_labels),
    Migration(10, "create_search_feedback_telemetry", _create_search_feedback_telemetry),
    Migration(11, "create_learning_sessions", _create_learning_sessions),
    Migration(12, "create_learning_reviews", _create_learning_reviews),
    Migration(13, "create_learning_knowledge_candidates", _create_learning_knowledge_candidates),
    Migration(14, "create_ontology_schema", _create_ontology_schema),
    Migration(15, "create_ontology_shadow_events", _create_ontology_shadow_events),
    Migration(16, "extend_ontology_relation_lifecycle", _extend_ontology_relation_lifecycle),
    Migration(17, "extend_ontology_search_feedback", _extend_ontology_search_feedback),
    Migration(18, "create_knowledge_baselines", _create_knowledge_baselines),
    Migration(19, "add_learning_transfer_evidence", _add_learning_transfer_evidence),
    Migration(20, "add_llm_auth_and_embedding_settings", _add_llm_auth_and_embedding_settings),
    Migration(21, "add_llm_model_name_to_user_settings", _add_llm_model_name_to_user_settings),
    Migration(22, "create_pg_search_bm25_indexes", _create_pg_search_bm25_indexes),
    Migration(23, "create_embedding_bindings", _create_embedding_bindings),
    Migration(24, "remove_embedding_bindings", _remove_embedding_bindings),
    Migration(25, "clear_legacy_openai_oauth_token_columns", _clear_legacy_openai_oauth_token_columns),
    Migration(26, "clear_legacy_llm_api_key_columns", _clear_legacy_llm_api_key_columns),
    Migration(27, "add_user_lifecycle_identity", _add_user_lifecycle_identity),
    Migration(28, "add_iam_user_lifecycle_inbox", _add_iam_user_lifecycle_inbox),
    Migration(29, "add_iam_user_service_access_inbox", _add_iam_user_service_access_inbox),
    Migration(30, "create_document_library", _create_document_library),
    Migration(31, "upgrade_baseline_management", _upgrade_baseline_management),
    Migration(32, "index_graph_lookup", _index_graph_lookup),
    Migration(33, "index_catalog_search", _index_catalog_search),
    Migration(34, "catalog_keyset_indexes", create_catalog_indexes),
    Migration(35, "durable_mcp_tasks", _create_mcp_tasks),
)


def run_database_migrations(db_manager, migrations: Iterable[Migration] = MIGRATIONS) -> list[int]:
    """미적용 스키마 변경을 버전 순서대로 하나의 트랜잭션에서 적용합니다."""
    applied_now: list[int] = []
    ordered = sorted(migrations, key=lambda migration: migration.version)
    if len({migration.version for migration in ordered}) != len(ordered):
        raise ValueError("마이그레이션 버전은 중복될 수 없습니다.")

    with db_manager.transaction() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(7216042026);")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS knowledge_schema_migrations (
                version INTEGER PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                applied_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("SELECT version FROM knowledge_schema_migrations;")
        applied = {row[0] for row in cur.fetchall()}

        for migration in ordered:
            if migration.version in applied:
                continue
            migration.apply(cur)
            cur.execute(
                "INSERT INTO knowledge_schema_migrations (version, name) VALUES (%s, %s);",
                (migration.version, migration.name),
            )
            applied_now.append(migration.version)

    return applied_now
