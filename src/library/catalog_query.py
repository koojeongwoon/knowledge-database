"""Catalog count and ranked keyset queries. All user input is bound by psycopg."""

import re
from dataclasses import dataclass

from src.library.pagination import Page

SEMANTIC_LIMIT = 20
_AFTER_SEMANTIC = SEMANTIC_LIMIT + 1


def _literal_pattern(text):
    return "%" + text.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def _indexed(term):
    return re.search(r"[^\W_]{3}", term) is not None


def _contains(column, name, term, args):
    if _indexed(term):
        args[name] = _literal_pattern(term)
        return f"{column} LIKE %({name})s ESCAPE '!'"
    args[name] = term
    return f"strpos({column},%({name})s)>0"


def _legacy_match(term, name, args):
    if _indexed(term):
        text = "knowledge_chunk_text(title,file_path,raw_frontmatter,parent_content)"
        match = _contains(text, name, term, args)
        return f"""(d.file_path,d.content_hash) IN (
            SELECT file_path,content_hash FROM knowledge_documents WHERE owner_id=%(owner)s AND {match}
        )"""
    args[name] = term
    return f"""(
        strpos(knowledge_chunk_text(d.title,d.file_path,d.raw_frontmatter,d.parent_content),%({name})s)>0
        OR EXISTS (SELECT FROM knowledge_documents k WHERE k.owner_id=d.owner_id
            AND k.file_path=d.file_path AND k.content_hash=d.content_hash AND k.chunk_index<>0
            AND strpos(lower(k.title || ' ' || k.parent_content),%({name})s)>0)
    )"""


_SHARED_TITLE = "coalesce(d.raw_frontmatter->>'title',d.title)"
_SHARED_METADATA = """jsonb_build_object('visibility','public','tags',d.tags,
                     'description',d.description,'aliases',d.raw_frontmatter->'aliases')"""
_SHARED_MATCH = f"""NOT EXISTS (
    SELECT FROM unnest(%(terms)s::text[]) AS term
    WHERE strpos(lower(concat_ws(' ',{_SHARED_TITLE},d.file_path,to_jsonb(d.tags)::text,
            d.raw_frontmatter->>'aliases',d.description,d.parent_content)),term)=0
      AND NOT EXISTS (SELECT FROM knowledge_documents k
        WHERE k.owner_id=d.owner_id AND k.file_path=d.file_path AND k.content_hash=d.content_hash
          AND strpos(lower(concat_ws(' ',k.title,k.parent_content)),term)>0)
)"""


@dataclass(frozen=True)
class Source:
    table: str
    visible: str
    title: str
    shared: bool = False
    library: bool = False


_LIBRARY = Source(
    "knowledge_library_documents",
    "d.owner_id=%(owner)s",
    "d.title", library=True,
)
_LEGACY = Source(
    "knowledge_documents",
    """d.owner_id=%(owner)s AND d.chunk_index=0
       AND (d.file_path LIKE 'qa/%%' OR d.file_path LIKE 'topics/%%')
       AND NOT EXISTS (SELECT FROM knowledge_library_documents l
                       WHERE l.owner_id=d.owner_id AND l.file_path=d.file_path)""",
    "d.title",
)
_PUBLIC = Source(
    "knowledge_live_documents",
    """d.explicitly_public AND d.chunk_index=0 AND d.owner_id<>%(owner)s
       AND d.file_path LIKE 'topics/%%'""",
    _SHARED_TITLE, shared=True,
)


def _ordered(columns, backwards):
    order = " DESC" if backwards else " ASC"
    return ", ".join(column + order for column in columns)


_ORDER = ("title_rank", "semantic_rank", "opened_key", "updated_key", "file_path", "shared_id")


def position(row):
    return (row["title_rank"], row["semantic_rank"], row["opened_key"], row["updated_key"],
            row["path"], row["shared_id"])


def _seek(order, rank, page):
    """Return None for an excluded band, an empty string for an entire band."""
    if not page.anchor:
        return ""
    if isinstance(rank, int):
        # A fixed title rank with no semantic hit sorts as a single group.
        group = (rank, _AFTER_SEMANTIC)
        boundary = page.anchor[:2]
        if group != boundary:
            include = group < boundary if page.backwards else group > boundary
            return "" if include else None
    fields = ", ".join(field for _, field in order)
    values = ", ".join(f"%({name})s" for name, _ in order)
    compare = "<" if page.backwards else ">"
    return f"({fields}) {compare} ({values})"


class CatalogQuery:
    """Merge at most K keys per disjoint source and rank before reading bodies."""

    def __init__(self, owner, scope, section, query, terms, matches, recent=False):
        self.sources = {"mine": (_LIBRARY, _LEGACY), "archive": (_LIBRARY,), "shared": (_PUBLIC,)}[scope]
        self.query = query.lower()
        self.terms = terms
        self.recent = recent
        self.semantic = bool(matches)
        self.archived = scope == "archive"
        self.shared = scope == "shared"
        self.args = dict(owner=owner, query=self.query, terms=terms,
                         matches=list(matches), section=section + "/")
        self.section = " AND starts_with(d.file_path,%(section)s)" if section != "all" else ""

    def _visible(self, source):
        clause = source.visible + self.section
        if source.library:
            clause += " AND d.archived_at IS NOT NULL" if self.archived else " AND d.archived_at IS NULL"
        return clause

    def _match(self, source):
        if not self.terms:
            return "TRUE"
        if source.shared:
            return _SHARED_MATCH
        parts = []
        for i, term in enumerate(self.terms):
            name = f"term{i}"
            if source.library:
                parts.append(_contains("d.search_text", name, term, self.args))
            else:
                parts.append(_legacy_match(term, name, self.args))
        return " AND ".join(parts)

    def count_sql(self):
        counts = []
        for source in self.sources:
            match = self._match(source)
            if self.semantic:
                match = f"({match}) OR d.file_path=ANY(%(matches)s::text[])"
            counts.append(f"""(SELECT count(*) FROM {source.table} d
                               WHERE {self._visible(source)} AND ({match}))""")
        return "SELECT " + " + ".join(counts) + " AS total", self.args

    def _bands(self, source):
        if not self.terms:
            yield 2, "TRUE"
            return
        title = f"lower({source.title})"
        exact = f"{title}=%(query)s"
        # Hangul has no case variants. Avoid folding every title for a short
        # literal that has no trigram and therefore needs a substring check.
        search_title = source.title if re.fullmatch("[가-힣]{1,2}", self.query) else title
        contains = _contains(search_title, "title_pattern", self.query, self.args)
        # Semantic results have a distinct array position within each title band.
        # Only these rows need a per-document title rank expression.
        if self.semantic:
            yield f"CASE WHEN {exact} THEN 0 WHEN {contains} THEN 1 ELSE 2 END", "d.file_path=ANY(%(matches)s::text[])"
        yield 0, exact
        yield 1, f"{contains} AND NOT ({exact})"
        yield 2, f"NOT ({contains}) AND ({self._match(source)})"

    def _branch(self, source, rank, condition, page):
        semantic = isinstance(rank, str)
        filters = [self._visible(source)]
        if self.semantic and not semantic:
            filters.append("d.file_path<>ALL(%(matches)s::text[])")
        semantic_rank = "array_position(%(matches)s::text[],d.file_path)" if semantic else str(_AFTER_SEMANTIC)
        opened = "0::bigint"
        if self.recent:
            opened = "9223372036854775807::bigint"
            if source.library:
                opened = f"CASE WHEN d.opened_at IS NULL THEN {opened} ELSE knowledge_catalog_time(d.opened_at) END"
        updated = "knowledge_catalog_time(d.updated_at)"
        shared_id = "d.id" if source.shared else "NULL::int"
        # Eliminate constant parts of the tuple so the remaining range is
        # directly seekable, even when many rows have the same updated_at.
        order = [("updated_key", updated), ("file_path", "d.file_path")]
        if source.shared:
            order.append(("shared_id", shared_id))
        if self.recent:
            order.insert(0, ("opened_key", opened))
        if semantic:
            order = [("title_rank", rank), ("semantic_rank", semantic_rank)] + order
        seek = _seek(order, rank, page)
        if seek is None:
            return None
        ordering = _ordered([name for name, _ in order], page.backwards)
        columns = f"""d.owner_id, d.file_path, {shared_id} AS shared_id,
                   {rank} AS title_rank, {semantic_rank} AS semantic_rank,
                   {opened} AS opened_key, {updated} AS updated_key,
                   {"NULL::int" if source.library else "d.id"} AS chunk_id"""
        relation = f"FROM {source.table} d WHERE " + " AND ".join(f"({clause})" for clause in filters)
        ordered_relation = relation + (f" AND ({seek})" if seek else "")
        # A common trigram can make the bitmap cover the whole table. Try a
        # bounded ordered prefix. Only a full prefix is sufficient proof of
        # the exact top K. For sparse matches use the complete trigram query.
        probe = (rank == 1 and _indexed(self.query)) or (
            rank == 2 and source.library and any(_indexed(t) for t in self.terms)
        )
        if not probe or self.recent or page.offset:
            return f"(SELECT {columns} {ordered_relation} AND ({condition}) ORDER BY {ordering} LIMIT %(take)s)"

        scan_order = _ordered([field for _, field in order], page.backwards)
        # Sort the sparse path on the original timestamp rather than the seek
        # expression. This lets the planner choose a selective GIN scan even
        # for a cursor deep within a timestamp tie.
        sparse_order = "d.updated_at " + ("ASC" if page.backwards else "DESC")
        sparse_order += ", " + _ordered(["d.file_path"] + (["d.id"] if source.shared else []), page.backwards)
        # Test the range on the GIN hits instead of making it a competing
        # B-tree scan. PostgreSQL can severely underestimate rows within a tie.
        sparse = relation + (f" AND (({seek}) IS TRUE)" if seek else "")
        return f"""(
            WITH hot AS MATERIALIZED (
                SELECT {columns}
                FROM (SELECT d.* {ordered_relation} ORDER BY {scan_order} LIMIT %(probe)s) d
                WHERE {condition} ORDER BY {ordering} LIMIT %(take)s
            ), filled AS (SELECT count(*)=%(take)s AS ok FROM hot)
            SELECT * FROM hot WHERE (SELECT ok FROM filled)
            UNION ALL
            (SELECT {columns} {sparse} AND ({condition}) AND NOT (SELECT ok FROM filled)
             ORDER BY {sparse_order} LIMIT %(take)s)
        )"""

    def _candidates(self, page, ordering):
        if page.anchor:
            self.args.update(zip(_ORDER, page.anchor))
        self.args.update(take=page.take, rows=page.size + 1, offset=page.offset, probe=page.size * 3 + 1)
        preferred, ordinary = [], []
        for source in self.sources:
            for rank, condition in self._bands(source):
                branch = self._branch(source, rank, condition, page)
                if branch:
                    (ordinary if rank == 2 else preferred).append(branch)
        # Every ordinary match sorts after every title/semantic match. In
        # reverse the order swaps. Skip the other scans when K is satisfied.
        first, second = (ordinary, preferred) if page.backwards else (preferred, ordinary)
        candidates = " UNION ALL ".join(first or second)
        leading = ""
        if first and second:
            leading = f"""leading_hits AS MATERIALIZED (
                SELECT * FROM ({candidates}) AS preferred ORDER BY {ordering} LIMIT %(take)s
            ),"""
            candidates = f"""SELECT * FROM leading_hits UNION ALL
                (SELECT * FROM ({" UNION ALL ".join(second)}) AS following
                 ORDER BY {ordering} LIMIT (SELECT %(take)s-count(*) FROM leading_hits))"""
        return leading, candidates

    def page_sql(self, page: Page):
        ordering = _ordered(_ORDER, page.backwards)
        leading, candidates = self._candidates(page, ordering)
        offset = "OFFSET %(offset)s" if page.offset else ""
        title = _SHARED_TITLE if self.shared else "d.title"
        metadata = _SHARED_METADATA if self.shared else "d.raw_frontmatter"
        # Limit before fetching the original text or expanding old sections.
        sql = f"""
            WITH {leading} winners AS MATERIALIZED (
                SELECT * FROM ({candidates}) AS ranked
                ORDER BY {ordering} LIMIT %(rows)s {offset}
            ), page AS (
                SELECT w.*,coalesce(l.title,{title}) AS title,
                       coalesce(l.metadata,{metadata}) AS metadata,
                       coalesce(l.content_hash,d.content_hash) AS content_hash,
                       coalesce(l.updated_at,d.updated_at) AS updated_at,l.opened_at,l.archived_at,
                       coalesce(l.body,d.parent_content) AS body
                FROM winners w
                LEFT JOIN knowledge_library_documents l ON w.chunk_id IS NULL
                     AND l.owner_id=w.owner_id AND l.file_path=w.file_path
                LEFT JOIN knowledge_documents d ON d.id=w.chunk_id
            )
        """
        return sql, _ordered(["c." + name for name in _ORDER], page.backwards), self.args
