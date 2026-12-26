import hashlib
import json
import uuid
from typing import Any, Dict, List, Optional

from src.core.database.factory import DatabaseManager
from src.core.database.migrations import run_database_migrations


from src.core.security.sanitizer import sanitize_text

_FAILURE_REASONS = {
    "missing_answer", "irrelevant_results", "wrong_order",
    "insufficient_content", "intent_mismatch", "no_knowledge",
}
_RESULT_ISSUE_REASONS = {
    "outdated", "superseded", "wrong_relation", "contradictory",
    "unsafe", "insufficient", "unrelated",
}
_BEHAVIOR_ACTIONS = {"open", "copy", "cite", "follow_graph", "reformulate", "abandon"}
_ONTOLOGY_PREDICATES = {
    "uses", "depends_on", "is_a", "part_of", "supersedes", "contradicts",
    "prohibits", "requires", "related_to",
}
_ONTOLOGY_RULE_TYPES = {
    "prefer_current", "expose_conflict", "prohibit", "expand_relation", "none",
}


def redact_search_query(query: str) -> str:
    return sanitize_text(query)[:4000]


def document_activity(cur, owner_id: str, file_path: str) -> Dict[str, int]:
    """Count opens and searches with explicit evidence separately, across document versions."""
    cur.execute("""
        SELECT count(*) FILTER (WHERE action = 'open'),
               count(DISTINCT search_id) FILTER (WHERE action = 'cite')
        FROM knowledge_search_behavior_events
        WHERE owner_id = %s AND file_path = %s
    """, (owner_id, file_path))
    opened, adopted = cur.fetchone()
    return {"opened": opened, "adopted": adopted}


class SearchFeedbackService:
    def __init__(
        self, db_manager=None, pipeline_version: str = "graph-context-confidence-v1",
        ranking_config_version: str = "retrieval-v1", ontology_version: str = "none",
    ):
        self.db_manager = db_manager or DatabaseManager()
        self.pipeline_version = pipeline_version
        self.ranking_config_version = ranking_config_version
        self.ontology_version = ontology_version

    def initialize(self) -> None:
        run_database_migrations(self.db_manager)

    def record_event(self, owner_id: str, query: str, results: List[Dict[str, Any]]) -> str:
        search_id = str(uuid.uuid4())
        snapshots = []
        for rank, item in enumerate(results, 1):
            snapshots.append(self._snapshot(item, rank))
            for graph_item in item.get("graph_context", []):
                snapshots.append(self._snapshot(graph_item, None))
        with self.db_manager.transaction() as cur:
            cur.execute("""
                INSERT INTO knowledge_search_events (
                    search_id, owner_id, query_text, query_hash, returned_results,
                    result_count, pipeline_version, ranking_config_version,
                    ontology_version, candidate_count, trace_sampled
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, TRUE)
            """, (
                search_id, owner_id, redact_search_query(query),
                hashlib.sha256(query.encode("utf-8")).hexdigest(),
                json.dumps(snapshots), len(snapshots), self.pipeline_version,
                self.ranking_config_version, self.ontology_version, len(snapshots),
            ))
            if snapshots:
                candidates = []
                for item in snapshots:
                    rank = item.get("rank")
                    relation_path = [{
                        "sources": item.get("graph_sources", []),
                        "target": item.get("graph_target", ""),
                        "weight": item.get("graph_weight", 0.0),
                    }] if item.get("retrieval_kind") == "graph" else []
                    candidates.append({
                        "file_path": item.get("file_path"), "chunk_index": item.get("matched_chunk_index"),
                        "retrieval_sources": item.get("search_sources", []),
                        "retrieval_kind": item.get("retrieval_kind", "direct"),
                        "vector_score": item.get("vector_similarity", 0.0),
                        "lexical_score": item.get("lexical_rank", 0.0),
                        "rrf_score": item.get("rrf_score", 0.0),
                        "reranker_score": item.get("reranker_score"), "rank": rank,
                        "relation_path": relation_path,
                        "score_components": {"vector": item.get("vector_similarity", 0.0),
                                             "lexical": item.get("lexical_rank", 0.0),
                                             "rrf": item.get("rrf_score", 0.0)},
                    })
                cur.execute("""
                    INSERT INTO knowledge_search_candidates (
                        search_id, owner_id, file_path, chunk_index, retrieval_sources,
                        retrieval_kind, vector_score, lexical_score, rrf_score,
                        reranker_score, pre_rule_rank, final_rank, exposed,
                        relation_path, decision, score_components
                    ) SELECT %s::uuid,%s,x.file_path,x.chunk_index,x.retrieval_sources,
                        x.retrieval_kind,x.vector_score,x.lexical_score,x.rrf_score,
                        x.reranker_score,x.rank,x.rank,TRUE,x.relation_path,'include',x.score_components
                    FROM jsonb_to_recordset(%s::jsonb) AS x(
                        file_path text,chunk_index int,retrieval_sources text[],retrieval_kind text,
                        vector_score real,lexical_score real,rrf_score real,reranker_score real,
                        rank int,relation_path jsonb,score_components jsonb)
                """, (search_id, owner_id, json.dumps(candidates)))
        return search_id

    @staticmethod
    def _snapshot(item: Dict[str, Any], rank: Optional[int]) -> Dict[str, Any]:
        return {
            "file_path": item.get("file_path"), "title": item.get("title", ""),
            "rank": rank, "vector_similarity": float(item.get("vector_similarity", 0.0)),
            "lexical_rank": float(item.get("lexical_rank", 0.0)),
            "rrf_score": float(item.get("rrf_score", 0.0)),
            "reranker_score": item.get("reranker_score"),
            "retrieval_kind": item.get("retrieval_kind", "direct"),
            "search_sources": item.get("search_sources", []),
            "vector_chunk_index": item.get("vector_chunk_index"),
            "keyword_chunk_index": item.get("keyword_chunk_index"),
            "matched_chunk_index": item.get("matched_chunk_index"),
            "matched_chunk_preview": item.get("matched_chunk_preview", item.get("content", ""))[:500],
            "graph_weight": float(item.get("graph_weight", 0.0)),
            "graph_sources": item.get("graph_sources", []),
            "graph_target": item.get("graph_target", ""),
            "citation_count": int(item.get("citation_count", 0)),
        }

    def list_recent(self, owner_id: str, limit: int = 30) -> List[Dict[str, Any]]:
        with self.db_manager.cursor() as cur:
            cur.execute("""
                SELECT e.search_id, e.query_text, e.returned_results, e.result_count,
                       e.pipeline_version, e.created_at,
                       f.relevant_paths, f.irrelevant_paths, f.expected_no_answer,
                       f.missing_answer_path, f.notes, f.labeled_at,
                       f.partially_relevant_paths, f.satisfaction, f.failure_reasons,
                       f.expected_relations, f.expected_graph_paths, f.forbidden_paths,
                       f.expected_rule_types, f.ontology_notes,
                       e.ranking_config_version, e.ontology_version, e.candidate_count,
                       COALESCE((
                           SELECT jsonb_agg(jsonb_build_object(
                               'file_path', rf.file_path,
                               'relevance_grade', rf.relevance_grade,
                               'issue_reasons', rf.issue_reasons,
                               'preferred_replacement_path', rf.preferred_replacement_path,
                               'relation_helpful', rf.relation_helpful,
                               'ontology_context_grade', rf.ontology_context_grade,
                               'relation_path_correct', rf.relation_path_correct,
                               'rule_application_correct', rf.rule_application_correct,
                               'notes', rf.notes
                           ) ORDER BY rf.file_path)
                           FROM knowledge_search_result_feedback rf
                           WHERE rf.search_id = e.search_id AND rf.owner_id = e.owner_id
                       ), '[]'::jsonb) AS result_feedback
                FROM knowledge_search_events e
                LEFT JOIN knowledge_search_feedback f
                  ON f.search_id = e.search_id AND f.owner_id = e.owner_id
                WHERE e.owner_id = %s
                ORDER BY e.created_at DESC
                LIMIT %s
            """, (owner_id, max(1, min(limit, 100))))
            columns = [column[0] for column in cur.description]
            rows = []
            for row in cur.fetchall():
                item = dict(zip(columns, row))
                item["search_id"] = str(item["search_id"])
                item["created_at"] = item["created_at"].isoformat()
                item["labeled_at"] = item["labeled_at"].isoformat() if item["labeled_at"] else None
                rows.append(item)
            return rows

    def graph_for_event(self, owner_id: str, search_id: str) -> Dict[str, Any]:
        with self.db_manager.cursor() as cur:
            cur.execute("""
                SELECT query_text, returned_results, pipeline_version, created_at
                FROM knowledge_search_events
                WHERE search_id = %s AND owner_id = %s
            """, (search_id, owner_id))
            row = cur.fetchone()
        if not row:
            raise KeyError("검색 이벤트를 찾을 수 없습니다.")
        results = row[1] if isinstance(row[1], list) else json.loads(row[1])
        nodes = [{"data": {"id": "query", "kind": "query", "label": row[0], "query": row[0]}}]
        edges = []
        document_ids = {}
        for index, result in enumerate(results):
            path = result.get("file_path")
            if not path:
                continue
            doc_id = f"doc:{path}"
            document_ids[path] = doc_id
            nodes.append({"data": {
                "id": doc_id, "kind": "graph" if result.get("retrieval_kind") == "graph" else "document",
                "label": result.get("title") or path.rsplit("/", 1)[-1], "file_path": path,
                "rank": result.get("rank"), "vector_similarity": result.get("vector_similarity", 0),
                "lexical_rank": result.get("lexical_rank", 0), "rrf_score": result.get("rrf_score", 0),
                "retrieval_kind": result.get("retrieval_kind", "direct"),
                "graph_weight": result.get("graph_weight", 0), "citation_count": result.get("citation_count", 0),
            }})
            chunk_indexes = []
            for source, field in (("vector", "vector_chunk_index"), ("keyword", "keyword_chunk_index")):
                chunk_index = result.get(field)
                if chunk_index is None or (source, chunk_index) in chunk_indexes:
                    continue
                chunk_indexes.append((source, chunk_index))
                chunk_id = f"chunk:{path}:{source}:{chunk_index}"
                nodes.append({"data": {
                    "id": chunk_id, "parent": doc_id, "kind": "chunk", "source": source,
                    "label": f"{source} chunk #{chunk_index}", "file_path": path,
                    "chunk_index": chunk_index, "preview": result.get("matched_chunk_preview", ""),
                    "vector_similarity": result.get("vector_similarity", 0),
                    "lexical_rank": result.get("lexical_rank", 0), "rrf_score": result.get("rrf_score", 0),
                }})
                edges.append({"data": {"id": f"hit:{index}:{source}", "source": "query", "target": chunk_id, "kind": source}})
            if not chunk_indexes:
                edges.append({"data": {"id": f"hit:{index}", "source": "query", "target": doc_id, "kind": result.get("retrieval_kind", "direct")}})
        for index, result in enumerate(results):
            if result.get("retrieval_kind") != "graph":
                continue
            target_id = document_ids.get(result.get("file_path"))
            for source_path in result.get("graph_sources", []):
                source_id = document_ids.get(source_path)
                if source_id and target_id:
                    edges.append({"data": {"id": f"graph:{index}:{source_path}", "source": source_id, "target": target_id, "kind": "graph"}})
        return {
            "search_id": search_id, "query_text": row[0], "pipeline_version": row[2],
            "created_at": row[3].isoformat(), "nodes": nodes, "edges": edges,
        }

    def submit(
        self, owner_id: str, search_id: str, relevant_paths: List[str],
        irrelevant_paths: List[str], expected_no_answer: bool,
        missing_answer_path: Optional[str] = None, notes: Optional[str] = None,
        partially_relevant_paths: Optional[List[str]] = None,
        satisfaction: Optional[str] = None,
        failure_reasons: Optional[List[str]] = None,
        result_feedback: Optional[List[Dict[str, Any]]] = None,
        expected_relations: Optional[List[Dict[str, str]]] = None,
        expected_graph_paths: Optional[List[List[str]]] = None,
        forbidden_paths: Optional[List[str]] = None,
        expected_rule_types: Optional[List[str]] = None,
        ontology_notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        partially_relevant_paths = partially_relevant_paths or []
        failure_reasons = failure_reasons or []
        result_feedback = result_feedback or []
        expected_relations = expected_relations or []
        expected_graph_paths = expected_graph_paths or []
        forbidden_paths = forbidden_paths or []
        expected_rule_types = expected_rule_types or []
        if satisfaction not in (None, "satisfied", "partial", "dissatisfied"):
            raise ValueError("올바르지 않은 전체 만족도입니다.")
        if not set(failure_reasons) <= _FAILURE_REASONS:
            raise ValueError("올바르지 않은 불만족 이유입니다.")
        if len(expected_relations) > 20 or len(expected_graph_paths) > 20 or len(forbidden_paths) > 20:
            raise ValueError("온톨로지 평가 항목은 종류별로 최대 20개까지 저장할 수 있습니다.")
        if not set(expected_rule_types) <= _ONTOLOGY_RULE_TYPES:
            raise ValueError("올바르지 않은 기대 규칙입니다.")
        for relation in expected_relations:
            if not isinstance(relation, dict):
                raise ValueError("기대 관계는 주체, 관계, 대상 구조여야 합니다.")
            if not all(str(relation.get(key, "")).strip() for key in ("subject", "predicate", "object")):
                raise ValueError("기대 관계에는 주체, 관계, 대상이 모두 필요합니다.")
            if relation["predicate"] not in _ONTOLOGY_PREDICATES:
                raise ValueError("올바르지 않은 기대 관계 유형입니다.")
        if any(
            not isinstance(path, list) or len(path) < 2 or
            any(not isinstance(node, str) or not node.strip() for node in path)
            for path in expected_graph_paths
        ):
            raise ValueError("기대 그래프 경로는 두 개 이상의 경로 요소가 필요합니다.")
        feedback_paths = set()
        for item in result_feedback:
            path = item.get("file_path")
            grade = item.get("relevance_grade")
            reasons = set(item.get("issue_reasons") or [])
            if not path or path in feedback_paths:
                raise ValueError("문서별 평가는 서로 다른 유효한 경로여야 합니다.")
            if not isinstance(grade, int) or isinstance(grade, bool) or not 0 <= grade <= 3:
                raise ValueError("문서 관련도는 0부터 3 사이여야 합니다.")
            if not reasons <= _RESULT_ISSUE_REASONS:
                raise ValueError("올바르지 않은 문서 문제 이유입니다.")
            context_grade = item.get("ontology_context_grade")
            if context_grade is not None and (
                not isinstance(context_grade, int) or isinstance(context_grade, bool) or
                not 0 <= context_grade <= 3
            ):
                raise ValueError("온톨로지 맥락 관련도는 0부터 3 사이여야 합니다.")
            feedback_paths.add(path)
        if expected_no_answer and (relevant_paths or partially_relevant_paths):
            raise ValueError("정답 없음과 정답 문서는 동시에 선택할 수 없습니다.")
        if set(relevant_paths) & set(irrelevant_paths):
            raise ValueError("같은 문서를 정답과 오답으로 동시에 선택할 수 없습니다.")
        labeled_sets = [set(relevant_paths), set(partially_relevant_paths), set(irrelevant_paths)]
        if any(labeled_sets[i] & labeled_sets[j] for i in range(3) for j in range(i + 1, 3)):
            raise ValueError("같은 문서에 여러 관련도 라벨을 지정할 수 없습니다.")
        with self.db_manager.transaction() as cur:
            cur.execute(
                "SELECT returned_results FROM knowledge_search_events WHERE search_id = %s AND owner_id = %s",
                (search_id, owner_id),
            )
            row = cur.fetchone()
            if not row:
                raise KeyError("검색 이벤트를 찾을 수 없습니다.")
            returned = row[0] if isinstance(row[0], list) else json.loads(row[0])
            returned_paths = {item.get("file_path") for item in returned}
            if not set(relevant_paths + partially_relevant_paths + irrelevant_paths) <= returned_paths:
                raise ValueError("반환되지 않은 문서는 relevant/irrelevant로 지정할 수 없습니다.")
            if not feedback_paths <= returned_paths:
                raise ValueError("반환되지 않은 문서는 평가할 수 없습니다.")
            cur.execute("""
                INSERT INTO knowledge_search_feedback (
                    search_id, owner_id, relevant_paths, irrelevant_paths,
                    expected_no_answer, missing_answer_path, notes, labeled_by, labeled_at,
                    partially_relevant_paths, satisfaction, failure_reasons,
                    expected_relations, expected_graph_paths, forbidden_paths,
                    expected_rule_types, ontology_notes
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, %s, %s, %s,
                    %s::jsonb, %s::jsonb, %s, %s, %s
                )
                ON CONFLICT (owner_id, search_id) DO UPDATE SET
                    relevant_paths = EXCLUDED.relevant_paths,
                    irrelevant_paths = EXCLUDED.irrelevant_paths,
                    expected_no_answer = EXCLUDED.expected_no_answer,
                    missing_answer_path = EXCLUDED.missing_answer_path,
                    notes = EXCLUDED.notes,
                    partially_relevant_paths = EXCLUDED.partially_relevant_paths,
                    satisfaction = EXCLUDED.satisfaction,
                    failure_reasons = EXCLUDED.failure_reasons,
                    expected_relations = EXCLUDED.expected_relations,
                    expected_graph_paths = EXCLUDED.expected_graph_paths,
                    forbidden_paths = EXCLUDED.forbidden_paths,
                    expected_rule_types = EXCLUDED.expected_rule_types,
                    ontology_notes = EXCLUDED.ontology_notes,
                    labeled_by = EXCLUDED.labeled_by,
                    labeled_at = CURRENT_TIMESTAMP
                RETURNING labeled_at
            """, (
                search_id, owner_id, relevant_paths, irrelevant_paths,
                expected_no_answer, missing_answer_path or None, notes or None, owner_id,
                partially_relevant_paths, satisfaction, failure_reasons,
                json.dumps(expected_relations), json.dumps(expected_graph_paths),
                forbidden_paths, expected_rule_types, ontology_notes or None,
            ))
            labeled_at = cur.fetchone()[0]
            cur.execute(
                "DELETE FROM knowledge_search_result_feedback WHERE search_id = %s AND owner_id = %s",
                (search_id, owner_id),
            )
            for item in result_feedback:
                cur.execute("""
                    INSERT INTO knowledge_search_result_feedback (
                        search_id, owner_id, file_path, relevance_grade, issue_reasons,
                        preferred_replacement_path, relation_helpful, notes
                        , ontology_context_grade, relation_path_correct,
                        rule_application_correct
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    search_id, owner_id, item["file_path"], item["relevance_grade"],
                    item.get("issue_reasons") or [], item.get("preferred_replacement_path") or None,
                    item.get("relation_helpful"), item.get("notes") or None,
                    item.get("ontology_context_grade"), item.get("relation_path_correct"),
                    item.get("rule_application_correct"),
                ))
        return {"search_id": search_id, "labeled_at": labeled_at.isoformat()}

    def record_behavior(
        self, owner_id: str, search_id: str, action: str,
        file_path: Optional[str] = None, position: Optional[int] = None,
    ) -> Dict[str, Any]:
        if action not in _BEHAVIOR_ACTIONS:
            raise ValueError("올바르지 않은 검색 행동입니다.")
        with self.db_manager.transaction() as cur:
            cur.execute(
                "SELECT returned_results FROM knowledge_search_events WHERE search_id = %s AND owner_id = %s",
                (search_id, owner_id),
            )
            row = cur.fetchone()
            if not row:
                raise KeyError("검색 이벤트를 찾을 수 없습니다.")
            returned = row[0] if isinstance(row[0], list) else json.loads(row[0])
            returned_paths = {item.get("file_path") for item in returned}
            if file_path and file_path not in returned_paths:
                raise ValueError("반환되지 않은 문서의 행동은 기록할 수 없습니다.")
            cur.execute("""
                INSERT INTO knowledge_search_behavior_events (
                    search_id, owner_id, file_path, action, position
                ) VALUES (%s, %s, %s, %s, %s)
                RETURNING occurred_at
            """, (search_id, owner_id, file_path, action, position))
            occurred_at = cur.fetchone()[0]
            result: Dict[str, Any] = {"search_id": search_id, "occurred_at": occurred_at.isoformat()}
            if file_path and action in {"open", "cite"}:
                result["activity"] = document_activity(cur, owner_id, file_path)
        return result
