"""Explicit decisions tied to the exact evidence the owner reviewed."""

import json
import re
from datetime import date

from src.core.storage.versions import WriteConflict, content_hash
from src.library import notes
from src.library.catalog import excerpt, strings, visibility
from src.wiki.domain.parser import comparable_hash, parse_markdown_content
from src.wiki.library_repository import (
    check_projection,
    project_document,
    projection_hash,
    remember,
)


def _record(cur, owner, kind, key, fingerprint, decision, note):
    cur.execute(
        """
        INSERT INTO knowledge_review_decisions AS r(owner_id,kind,item_key,fingerprint,decision,note)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (owner_id,kind,item_key) DO UPDATE SET fingerprint=excluded.fingerprint,
        decision=excluded.decision, note=excluded.note, updated_at=now()
    """,
        (owner, kind, key, fingerprint, decision, note or ""),
    )


def record(ws, kind, key, fingerprint, decision, note=""):
    with ws.db.transaction() as cur:
        _record(cur, ws.owner, kind, key, fingerprint, decision, note)
    return {"decision": decision}


def inbox_list(ws, query=""):
    decisions = {
        r["item_key"]: r
        for r in ws.rows(
            """
        SELECT item_key,decision,note,updated_at FROM knowledge_review_decisions
        WHERE owner_id=%s AND kind='inbox'
    """,
            (ws.owner,),
        )
    }
    items = ws.inbox.list_items()
    terms = query.lower().split()
    for item in items:
        item["review"] = decisions.get(item["id"])
        if item["type"] == "link":
            item["content_status"] = "metadata_only"
        elif int(item.get("size") or 0) > 2 * 1024 * 1024:
            item["content_status"] = "too_large"
        elif (
            item.get("subtype") == "derived_markdown"
            or str(item.get("content_type")).startswith("text/")
            or str(item.get("filename", "")).lower().endswith((".md", ".txt", ".json", ".csv"))
        ):
            item["content_status"] = "readable"
        else:
            item["content_status"] = "unsupported"
    return {
        "items": [
            item
            for item in items
            if all(
                t in " ".join(str(item.get(k) or "") for k in ("title", "note", "url", "filename")).lower()
                for t in terms
            )
        ]
    }


def inbox_item(ws, item_id):
    result = ws.inbox.read_for_learning(item_id)
    signature = content_hash(json.dumps(result, ensure_ascii=False, sort_keys=True))
    decision = ws.one(
        """
        SELECT decision,note,updated_at FROM knowledge_review_decisions
        WHERE owner_id=%s AND kind='inbox' AND item_key=%s AND fingerprint=%s
    """,
        (ws.owner, item_id, signature),
    )
    linked = ws.rows(
        """SELECT file_path AS path,title FROM knowledge_library_catalog
                        WHERE owner_id=%s AND metadata->>'inbox_id'=%s""",
        (ws.owner, item_id),
    )
    return {**result, "fingerprint": signature, "review": decision, "linked": linked}


def review_inbox(ws, item_id, fingerprint, decision, note):
    result = inbox_item(ws, item_id)
    if fingerprint != result["fingerprint"]:
        raise WriteConflict("수집 자료가 변경됐습니다. 원문을 다시 확인하세요.")
    if decision == "reviewed" and not result["content"]:
        raise ValueError("읽을 수 있는 본문이 있는 자료만 검토 완료로 표시할 수 있습니다.")
    return record(ws, "inbox", item_id, fingerprint, decision, note)


def promote(ws, data):
    item_id = data["inbox_id"]
    result = inbox_item(ws, item_id)
    if result["fingerprint"] != data["inbox_sha256"]:
        raise WriteConflict("검토한 자료와 현재 자료가 다릅니다.")
    if not result["content"] or (result["review"] or {}).get("decision") != "reviewed":
        raise ValueError("본문을 확인하고 먼저 검토 완료를 선택하세요.")
    data["request_id"] = "promotion:" + item_id + ":" + result["fingerprint"]
    data["sources"] = list(dict.fromkeys(["inbox:" + item_id, *data.get("sources", [])]))
    data["reviewed_on"] = str(result["review"]["updated_at"].date())
    data["inbox_sha256"] = content_hash(result["content"])
    return notes.create(ws, data)


def _pair_id(a, b):
    return content_hash(json.dumps(sorted((a, b)), ensure_ascii=False))


def _comparable(s):
    return re.sub(r"[\s._-]+", "", str(s).casefold())


def _summary(row):
    meta = row["metadata"]
    return {
        "path": row["file_path"],
        "title": row["title"],
        "hash": row["content_hash"],
        "claim": meta.get("conclusion") or excerpt(row["body"], [], 340, row["title"]),
        "conditions": meta.get("conditions"),
        "sources": strings(meta.get("sources")),
        "exceptions": meta.get("exceptions"),
        "counter_evidence": meta.get("counter_evidence"),
        "updated_at": row["updated_at"],
        "expires_on": meta.get("expires_on"),
        "visibility": visibility(row["file_path"], meta),
    }


def suggestions(ws, *, counts_only=False):
    records = ws.rows(
        """
        SELECT file_path,title,metadata,content_hash,updated_at,comparable_hash,
               CASE WHEN wiki_links IS NULL THEN body WHEN %s THEN '' ELSE left(body,600) END AS body,
               wiki_links IS NULL AS legacy
        FROM knowledge_library_catalog WHERE owner_id=%s AND archived_at IS NULL
        ORDER BY updated_at,file_path
    """,
        (counts_only, ws.owner),
    )
    decisions = {
        (r["kind"], r["item_key"], r["fingerprint"]): r
        for r in ws.rows(
            """
        SELECT * FROM knowledge_review_decisions WHERE owner_id=%s AND kind IN ('pair','expiry')
    """,
            (ws.owner,),
        )
    }
    previous = {}
    pairs, expired = [], []
    today = date.today()
    for row in records:
        fm = row["metadata"]
        current = {"path": row["file_path"], "hash": row["content_hash"]} if counts_only else _summary(row)
        try:
            deadline = date.fromisoformat(str(fm.get("expires_on")))
        except ValueError:
            deadline = None
        if deadline and deadline <= today:
            d = decisions.get(("expiry", current["path"], current["hash"])) or {}
            if d.get("decision") != "dismiss":
                expired.append({**current, "decision": d.get("decision"), "note": d.get("note")})
        names = [row["title"], *strings(fm.get("aliases"))]
        keys = [("같은 제목·별칭", _comparable(n)) for n in names if _comparable(n)]
        signature = comparable_hash(row["body"]) if row["legacy"] else row["comparable_hash"]
        if signature:
            keys.append(("같은 본문", signature))
        if fm.get("conclusion"):
            keys += [("같은 태그의 결론", _comparable(tag)) for tag in strings(fm.get("tags")) if tag]
        compared = set()
        for key in dict.fromkeys(keys):
            # Compare with the latest entry per group. Avoid O(n²) pair explosions.
            if key in previous:
                prior = previous[key]
                pair = _pair_id(prior["path"], current["path"])
                mark = _pair_id(prior["hash"], current["hash"])
                choice = decisions.get(("pair", pair, mark)) or {}
                if pair not in compared and choice.get("decision") in (None, "hold"):
                    pairs.append(
                        {
                            "older": prior,
                            "newer": current,
                            "reason": key[0],
                            "fingerprint": mark,
                            "decision": choice.get("decision"),
                            "note": choice.get("note"),
                        }
                    )
                    compared.add(pair)
            previous[key] = current
    if counts_only:
        return {"pairs": len(pairs), "expired": len(expired)}
    return {"pairs": pairs[::-1], "expired": expired}


def resolve_pair(ws, older, newer, fingerprint, decision, note):
    if older == newer:
        raise ValueError("서로 다른 두 문서를 선택하세요.")
    observed = {p: projection_hash(ws.db, ws.owner, notes.checked_path(p)) for p in (older, newer)}
    a, b = (ws.storage.read_text(notes.checked_path(path)) for path in (older, newer))
    ha, hb = content_hash(a), content_hash(b)
    if _pair_id(ha, hb) != fingerprint:
        raise WriteConflict("두 문서 중 하나가 변경됐습니다. 다시 비교해 주세요.")
    key = _pair_id(older, newer)
    if decision == "append":
        fields = parse_markdown_content(a)
        if visibility(older, fields["frontmatter"]) == "public":
            raise ValueError("공유 토픽으로 합칠 수 없습니다. 공개 내용을 직접 편집해 주세요.")
        source = parse_markdown_content(b)
        title = source["frontmatter"].get("title") or newer
        result = notes.edit(
            ws,
            older,
            ha,
            {"body": fields["body"] + f"\n\n## 추가 근거 · [[{newer}|{title}]]\n\n" + source["body"] + "\n"},
            reason="검토 후 근거 추가",
        )
        fingerprint = _pair_id(result["content_hash"], hb)
    with ws.db.transaction() as cur:
        if decision == "replace":
            # Retain the previous object and every released snapshot. Reversible in the archive.
            for path, source in sorted(((older, a), (newer, b))):
                check_projection(cur, ws.owner, path, observed[path], content_hash(source))
                project_document(cur, ws.owner, path, source)
            cur.execute(
                """SELECT file_path,content_hash FROM knowledge_library_documents
                           WHERE owner_id=%s AND file_path=ANY(%s) AND archived_at IS NULL
                           ORDER BY file_path FOR UPDATE""",
                (ws.owner, [older, newer]),
            )
            if dict(cur.fetchall()) != {older: ha, newer: hb}:
                raise WriteConflict("두 문서를 다시 확인하세요.")
            remember(cur, ws.owner, older, a, "교체 전")
            cur.execute(
                """UPDATE knowledge_library_documents SET archived_at=now()
                           WHERE owner_id=%s AND file_path=%s""",
                (ws.owner, older),
            )
            _record(cur, ws.owner, "replacement", older, ha, "replace", newer)
        _record(cur, ws.owner, "pair", key, fingerprint, decision, note)
    return {"decision": decision}


def overview(ws):
    jobs = ws.queue.list_jobs()
    for job in jobs:
        # Provider errors may contain credentials. Return only the category.
        job.pop("last_error", None)
    candidates = ws.rows(
        """
        SELECT candidate_id,session_id,candidate_type,title,description,tags,content,topic_name,
               topic_update_text,evidence_refs,status,approval_note,qa_file_path,created_at,
               updated_at < now()-interval '15 minutes' AS can_retry
        FROM knowledge_learning_knowledge_candidates WHERE owner_id=%s
        ORDER BY status IN ('pending','approved','committing') DESC,created_at DESC
    """,
        (ws.owner,),
    )
    changed = ws.rows(
        """
        SELECT r.release_id,r.name,r.version,b.file_path AS path,c.title,c.archived_at,
               (c.file_path IS NULL) AS missing
        FROM knowledge_baseline_documents b JOIN knowledge_baseline_releases r USING(owner_id,release_id)
        LEFT JOIN knowledge_library_catalog c ON c.owner_id=b.owner_id AND c.file_path=b.file_path
        WHERE b.owner_id=%s AND b.chunk_index=0 AND r.status='confirmed'
          AND (b.content_hash IS DISTINCT FROM c.content_hash OR c.archived_at IS NOT NULL)
        ORDER BY r.confirmed_at DESC
    """,
        (ws.owner,),
    )
    return {**suggestions(ws), "jobs": jobs, "candidates": candidates, "changed": changed}
