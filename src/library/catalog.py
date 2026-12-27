"""Paginated, owner-scoped catalog independent of embedding availability."""

import logging
import re
from collections import defaultdict

from src.retrieval.composition import create_wiki_searcher
from src.retrieval.feedback import SearchFeedbackService
from src.settings.documents import normalize_document_path
from src.wiki.domain.parser import extract_wiki_links

logger = logging.getLogger(__name__)


def strings(value):
    if not value:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def excerpt(body, terms, length=220, title=None):
    if title and (body or "").split("\n", 1)[0].strip() == "# " + str(title):
        body = body.partition("\n")[2]
    plain = re.sub(r"(?m)^#{1,6}\s+", "", body or "")
    plain = re.sub(r"!?\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda m: m[2] or m[1], plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    folded = plain.lower() if terms else ""
    match = next((i for t in terms if (i := folded.find(t)) >= 0), 0)
    offset = max(0, match - 48)
    return (
        ("…" if offset else "")
        + plain[offset : offset + length]
        + ("…" if len(plain) > offset + length else "")
    )


def visibility(path, metadata):
    return "public" if path.startswith("topics/") and metadata.get("visibility") == "public" else "private"


# Older installations have only the chunk table. Use all indexed sections for
# legacy keyword matching, until the source has been read into the catalog.
# Deduplicate identical section bytes. Only the first chunk position orders the preview.
_LEGACY = """
    SELECT string_agg(p.parent_content,E'\\n\\n' ORDER BY p.idx) FROM (
        SELECT parent_content COLLATE "C" AS parent_content, min(chunk_index) AS idx
        FROM knowledge_documents
        WHERE owner_id=c.owner_id AND file_path=c.file_path AND content_hash=c.content_hash
        GROUP BY parent_content COLLATE "C"
    ) p
"""
_OWN = """
    SELECT c.*, NULL::int AS shared_id FROM knowledge_library_catalog c
    WHERE c.owner_id=%s AND (c.archived_at IS NOT NULL)=%s
"""
# Keep bodies out of the window count and sort. Match each term in any
# section of the same legacy revision, including sections beyond chunk zero.
def _term_predicate(column, term, args):
    if not re.search(r"[^\W_]{3}", term):
        args.append(term)
        return f"strpos({column},%s)>0"
    literal = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    args.append("%" + literal + "%")
    return f"{column} LIKE %s ESCAPE '!'"


def _personal_source(owner, archived, terms, matches):
    args = [owner, archived]
    catalog = " AND ".join(_term_predicate("search_text", term, args) for term in terms)
    if matches:
        catalog = f"({catalog}) OR file_path=ANY(%s::text[])"
        args.append(list(matches))
    source = f"""
        SELECT owner_id,file_path,title,metadata,content_hash,updated_at,opened_at,archived_at,
               NULL::int AS shared_id, NULL::text AS body
        FROM knowledge_library_documents
        WHERE owner_id=%s AND (archived_at IS NOT NULL)=%s AND ({catalog})
    """
    if archived:
        return source, args

    args.append(owner)
    predicates = []
    for term in terms:
        # For short Korean terms a first-section hit avoids scanning sibling chunks.
        if not re.search(r"[^\W_]{3}", term):
            args.extend([term, term])
            predicates.append("""(
                strpos(knowledge_chunk_text(d.title,d.file_path,d.raw_frontmatter,d.parent_content),%s)>0
                OR EXISTS (SELECT FROM knowledge_documents k WHERE k.owner_id=d.owner_id
                    AND k.file_path=d.file_path AND k.content_hash=d.content_hash AND k.chunk_index<>0
                    AND strpos(lower(k.title || ' ' || k.parent_content),%s)>0)
            )""")
            continue
        args.append(owner)
        text = "knowledge_chunk_text(title,file_path,raw_frontmatter,parent_content)"
        predicate = _term_predicate(text, term, args)
        predicates.append(f"""(d.file_path,d.content_hash) IN (
            SELECT file_path,content_hash FROM knowledge_documents WHERE owner_id=%s AND {predicate}
        )""")
    legacy = " AND ".join(predicates)
    if matches:
        legacy = f"({legacy}) OR d.file_path=ANY(%s::text[])"
        args.append(list(matches))
    return source + f"""
        UNION ALL
        SELECT d.owner_id,d.file_path,d.title,d.raw_frontmatter,d.content_hash,d.updated_at,
               NULL,NULL,NULL,d.parent_content
        FROM knowledge_documents d
        WHERE d.owner_id=%s AND d.chunk_index=0
          AND (d.file_path LIKE 'qa/%%' OR d.file_path LIKE 'topics/%%')
          AND NOT EXISTS (SELECT FROM knowledge_library_documents l
                          WHERE l.owner_id=d.owner_id AND l.file_path=d.file_path)
          AND ({legacy})
    """, args


_SHARED = """
    SELECT owner_id, file_path, coalesce(raw_frontmatter->>'title',title) AS title,
           jsonb_build_object('visibility','public','tags',tags,'description',description,
                              'aliases',raw_frontmatter->'aliases') AS metadata,
           parent_content AS body,content_hash,updated_at,NULL::timestamptz AS opened_at,
           NULL::timestamptz AS archived_at,id AS shared_id
    FROM knowledge_live_documents
    WHERE explicitly_public AND chunk_index=0 AND owner_id<>%s AND file_path LIKE 'topics/%%'
"""
_STATE = """
    CASE WHEN c.archived_at IS NOT NULL THEN 'archived'
         WHEN j.status IS NOT NULL THEN j.status
         WHEN d.content_hash=c.content_hash THEN 'ready'
         ELSE 'missing' END AS index_status
"""
_JOINS = """
    LEFT JOIN knowledge_indexing_jobs j ON j.owner_id=c.owner_id AND j.file_path=c.file_path
    LEFT JOIN knowledge_documents d ON d.owner_id=c.owner_id AND d.file_path=c.file_path AND d.chunk_index=0
"""


def _storage_page(ws, terms, section, page, size):
    """List original keys on demand. No object reads, indexing, or projection writes."""
    paths = set()
    skipped = 0
    for root in ("qa", "topics") if section == "all" else (section,):
        for path in ws.storage.list_files(root, "*.md"):
            try:
                if (
                    normalize_document_path(path) != path
                    or len(path) > 512
                    or not path.startswith(root + "/")
                    or any(ord(ch) < 32 for ch in path)
                ):
                    raise ValueError
            except ValueError:
                skipped += 1
                continue
            paths.add(path)
    # Already archived notes remain accessible only from the archive.
    rows = ws.rows(
        f"""
        SELECT p.path, c.title, c.updated_at, c.file_path IS NULL AS storage_only,
               c.metadata->>'visibility' AS explicit_visibility, count(*) OVER() AS total,
               count(*) FILTER (WHERE c.file_path IS NULL) OVER() AS unlisted, {_STATE}
        FROM unnest(%s::text[]) AS p(path)
        LEFT JOIN knowledge_library_catalog c ON c.file_path=p.path AND c.owner_id=%s
        {_JOINS}
        WHERE c.archived_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM unnest(%s::text[]) AS term
            WHERE strpos(lower(concat_ws(' ',p.path,c.title)),term)=0
        )
        ORDER BY storage_only DESC, p.path DESC LIMIT %s OFFSET %s
        """,
        (sorted(paths), ws.owner, terms, size, (page - 1) * size),
    )
    total = rows[0]["total"] if rows else 0
    unlisted = rows[0]["unlisted"] if rows else 0
    for item in rows:
        path = item["path"]
        item.pop("total")
        item.pop("unlisted")
        explicit = item.pop("explicit_visibility")
        item.update(
            title=item["title"] or path.rsplit("/", 1)[-1],
            snippet=path,
            tags=[],
            shared_id=None,
            visibility=None if item["storage_only"] else visibility(path, {"visibility": explicit}),
        )
    return {
        "items": rows,
        "page": page,
        "size": size,
        "total": total,
        "unlisted": unlisted,
        "configured": True,
        "search_id": None,
        "warning": f"열 수 없는 경로 {skipped}건은 제외했습니다." if skipped else None,
    }


def search(ws, *, query="", scope="mine", section="all", page=1, size=20, semantic=False, recent=False):
    query = query.strip()
    terms = list(dict.fromkeys(query.lower().split()))
    if len(terms) > 20:
        raise ValueError("검색어는 20개 이하로 입력해 주세요.")
    if scope == "storage":
        return _storage_page(ws, terms, section, page, size)
    matches, warning = {}, None
    if semantic and query and scope == "mine":
        try:
            results = create_wiki_searcher(ws.db, ws.embeddings, owner_only=True).search(query, 20)
            matches = {item["file_path"]: item for item in results}
        except Exception as exc:
            logger.warning("Semantic retrieval unavailable (%s)", type(exc).__name__)
            warning = "의미 검색을 사용할 수 없어 제목·본문·태그·경로에서 찾았습니다."
    shared = scope == "shared"
    source = _SHARED if shared else _OWN
    args = [ws.owner] if shared else [ws.owner, scope == "archive"]
    personal_search = bool(terms) and not shared
    if personal_search:
        source, args = _personal_source(ws.owner, scope == "archive", terms, matches)
    filters = []
    if section in ("qa", "topics"):
        filters.append("starts_with(c.file_path,%s)")
        args.append(section + "/")
    if shared and terms:
        # Do not use LIKE for user input. %, _ and quotes must be literal.
        filters.append("""(c.file_path=ANY(%s::text[]) OR NOT EXISTS (
            SELECT 1 FROM unnest(%s::text[]) AS term WHERE
            strpos(lower(concat_ws(' ', c.title,c.file_path,c.metadata->>'tags',c.metadata->>'aliases',
                   c.metadata->>'description',c.metadata->>'conclusion',c.metadata->>'conditions',c.body)),term)=0
            AND NOT EXISTS(SELECT 1 FROM knowledge_documents k WHERE k.owner_id=c.owner_id
              AND k.file_path=c.file_path AND k.content_hash=c.content_hash
              AND strpos(lower(concat_ws(' ',k.title,k.parent_content)),term)>0)))""")
        args.extend([list(matches), terms])
    condition = " AND ".join(filters) or "TRUE"
    priority = ""
    if terms:
        priority = """(lower(c.title)=%s) DESC, (strpos(lower(c.title),%s)>0) DESC,
                      array_position(%s::text[],c.file_path) NULLS LAST,"""
        args.extend([query.lower(), query.lower(), list(matches)])
    order = "c.opened_at DESC NULLS LAST," if recent else ""
    preview = (
        f"""CASE WHEN NOT EXISTS(SELECT FROM knowledge_library_documents l
        WHERE l.owner_id=c.owner_id AND l.file_path=c.file_path) THEN coalesce(({_LEGACY}),c.body)
        ELSE c.body END"""
        if terms or shared
        else "c.body"
    )
    if personal_search:
        preview = f"""coalesce((SELECT l.body FROM knowledge_library_documents l
                       WHERE l.owner_id=c.owner_id AND l.file_path=c.file_path),({_LEGACY}),c.body)"""
    rows = ws.rows(
        f"""
        WITH selected AS ({source}), page AS (
            SELECT c.*,count(*) OVER() AS total FROM selected c WHERE {condition}
            ORDER BY {priority} {order} c.updated_at DESC,c.file_path,c.shared_id
            LIMIT %s OFFSET %s
        )
        SELECT c.file_path AS path, c.title,c.metadata,c.content_hash,c.opened_at,c.updated_at,
               c.total,c.shared_id,{preview} AS preview,{_STATE}
        FROM page c {_JOINS}
        ORDER BY {priority} {order} c.updated_at DESC,c.file_path,c.shared_id
    """,
        [*args, size, (page - 1) * size, *(args[-3:] if terms else [])],
    )
    total = rows[0]["total"] if rows else 0
    feedback = []
    for row in rows:
        row.pop("total")
        fm = row.pop("metadata") or {}
        item = matches.get(row["path"], {})
        text = row.pop("preview")
        if item and not any(t in text.lower() for t in terms):
            text = item.get("matched_chunk_preview") or item.get("content") or text
        row.update(
            tags=strings(fm.get("tags")),
            aliases=strings(fm.get("aliases")),
            visibility=visibility(row["path"], fm),
            source=fm.get("source"),
            snippet=excerpt(text, terms, title=row["title"]) or str(fm.get("description") or "")[:220],
            semantic=bool(item),
        )
        feedback.append(
            {
                **item,
                "file_path": row["path"],
                "title": row["title"],
                "matched_chunk_preview": row["snippet"],
                "search_sources": item.get("search_sources") or ["keyword"],
            }
        )
    search_id = None
    if scope == "mine" and query:
        try:
            search_id = SearchFeedbackService(ws.db, pipeline_version="personal-catalog-v1").record_event(
                ws.owner, query, feedback
            )
        except Exception as exc:
            logger.warning("Search feedback unavailable (%s)", type(exc).__name__)
            warning = (warning or "") + " 이번 검색은 평가 이력을 기록하지 못했습니다."
    return {
        "items": rows,
        "total": total,
        "page": page,
        "size": size,
        "warning": warning,
        "search_id": search_id,
        "configured": ws.configured,
    }


def home(ws):
    stats = ws.one(
        """
        SELECT (SELECT count(*) FROM knowledge_library_catalog WHERE owner_id=%s AND archived_at IS NULL) AS documents,
        (SELECT count(*) FROM knowledge_indexing_jobs WHERE owner_id=%s AND status='failed') AS failed,
        (SELECT count(*) FROM knowledge_indexing_jobs WHERE owner_id=%s AND status<>'failed') AS pending,
        (SELECT count(*) FROM knowledge_learning_reviews WHERE owner_id=%s AND status='scheduled' AND due_at<=now()) AS due,
        (SELECT count(*) FROM knowledge_learning_sessions WHERE owner_id=%s AND status='active') AS active,
        (SELECT count(*) FROM knowledge_learning_knowledge_candidates
           WHERE owner_id=%s AND status IN ('pending','approved','committing')) AS candidates,
        (SELECT count(*) FROM knowledge_baseline_drafts WHERE owner_id=%s AND status='pending') AS drafts,
        (SELECT count(DISTINCT b.release_id) FROM knowledge_baseline_documents b
          JOIN knowledge_baseline_releases r ON r.owner_id=b.owner_id AND r.release_id=b.release_id
          LEFT JOIN knowledge_library_catalog c ON c.owner_id=b.owner_id AND c.file_path=b.file_path
          WHERE b.owner_id=%s AND r.status='confirmed' AND b.chunk_index=0
            AND (b.content_hash IS DISTINCT FROM c.content_hash OR c.archived_at IS NOT NULL)) AS changed
    """,
        (ws.owner,) * 8,
    )
    from src.library.review import suggestions

    stats.update(suggestions(ws, counts_only=True))
    return {"configured": ws.configured, "stats": stats, "recent": search(ws, size=6, recent=True)["items"]}


def graph(ws, focus=None):
    """Resolve authored links separately from model/similarity recommendations."""
    docs = ws.rows(
        """
        SELECT file_path AS path,title,metadata->'aliases' AS aliases,
               metadata->'supersedes' AS supersedes, metadata->'sources' AS sources, wiki_links,
               CASE WHEN wiki_links IS NULL THEN body END AS legacy_body
        FROM knowledge_library_catalog WHERE owner_id=%s AND archived_at IS NULL ORDER BY updated_at DESC
    """,
        (ws.owner,),
    )
    names, paths = defaultdict(set), set()
    for doc in docs:
        path = doc["path"]
        paths.add(path)
        for name in [path, path[:-3], path.split("/")[-1][:-3], doc["title"], *strings(doc["aliases"])]:
            names[str(name).lower()].add(path)
    edges = {}
    for doc in docs:
        path = doc["path"]
        refs = doc.pop("wiki_links")
        legacy = doc.pop("legacy_body")
        if refs is None:
            refs = extract_wiki_links(legacy or "")
        refs.extend(strings(doc.pop("sources")))
        for name in [*refs, *strings(doc.pop("supersedes"))]:
            for dest in names[str(name).split("#")[0].lower()]:
                if dest != path and (not focus or focus in (dest, path)):
                    edges[path, dest] = "linked"
        doc.pop("aliases")
    inferred = ws.rows(
        """
        SELECT source_path,target_topic FROM knowledge_edges
        WHERE owner_id=%s AND source_path=ANY(%s) ORDER BY weight DESC
    """,
        (ws.owner, list(paths)),
    )
    for edge in inferred:
        path = edge["source_path"]
        for dest in names[edge["target_topic"].lower()]:
            if dest != path and (not focus or focus in (dest, path)):
                edges.setdefault((path, dest), "suggested")
    if focus:
        included = {p for pair in edges for p in pair}
        docs = [d for d in docs if d["path"] in included]
    return {"nodes": docs, "edges": [{"source": a, "target": b, "kind": k} for (a, b), k in edges.items()]}


def shared_document(ws, shared_id):
    row = ws.one(
        f"""
        SELECT c.file_path AS path,c.title,c.metadata,c.updated_at,c.shared_id,c.content_hash,({_LEGACY}) AS body
        FROM ({_SHARED}) c WHERE c.shared_id=%s
    """,
        (ws.owner, shared_id),
    )
    if not row:
        raise FileNotFoundError
    return dict(row, visibility="public", index_status="ready", read_only=True)
