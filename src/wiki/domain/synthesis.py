import datetime
import json
import re

from src.wiki.domain.parser import split_metadata


def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", text.lower())
    return re.sub(r"[-\s]+", "-", text).strip("-")


def markdown(metadata: dict, body: str) -> str:
    """JSON scalars/collections are YAML-safe, including quotes and line breaks."""
    header = []
    for key, value in metadata.items():
        plain_key = re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", key) and key.lower() not in {
            "null",
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
        }
        label = key if plain_key else json.dumps(key, ensure_ascii=False)
        data = json.dumps(value, ensure_ascii=False, default=str, allow_nan=False)
        header.append(f"{label}: {data}")
    return "---\n" + "\n".join(header) + "\n---\n" + body


def build_journal_markdown(
    title,
    description,
    tags,
    content,
    timestamp,
    visibility="private",
    *,
    source="agent-commit",
    record_id=None,
    extra=None,
) -> str:
    metadata = {
        **(extra or {}),
        "type": "QAJournal",
        "title": title,
        "description": description,
        "tags": tags,
        "timestamp": timestamp.isoformat(),
        "source": source,
        "visibility": "private",
    }
    if record_id:
        metadata["record_id"] = record_id
    return markdown(metadata, f"\n# {title}\n\n{content}\n")


def build_sidecar_markdown(filename: str, summary: dict, timestamp: datetime.datetime) -> str:
    return markdown(
        {
            "type": summary.get("type", "DocumentSummary"),
            "source_path": f"assets/{filename}",
            "title": summary.get("title", f"Summary: {filename}"),
            "description": summary.get("description", ""),
            "tags": summary.get("tags", []),
            "timestamp": timestamp.isoformat(),
            "visibility": "private",
        },
        f"\n{summary.get('content', '')}\n",
    )


def synthesize_topic(
    old_content: str, update_text: str, timestamp: datetime.datetime, record_id: str | None = None
) -> str:
    metadata, body = split_metadata(old_content)
    if record_id:
        ids = metadata.get("journal_ids", [])
        if not isinstance(ids, list):
            raise ValueError("토픽의 journal_ids 형식이 잘못됐습니다.")
        if record_id in ids:
            return old_content
        metadata["journal_ids"] = [*ids, record_id]
    metadata["timestamp"] = timestamp.isoformat()
    return markdown(metadata, body + f"\n\n### 업데이트 ({timestamp:%Y-%m-%d})\n{update_text or ''}")


def build_new_topic_markdown(
    topic_name, tags, update_text, timestamp, visibility="private", record_id=None
) -> str:
    return markdown(
        {
            "type": "TopicSummary",
            "title": topic_name,
            "description": f"자동 생성된 토픽 정리본: {topic_name}",
            "tags": tags,
            "timestamp": timestamp.isoformat(),
            "visibility": "public" if visibility == "public" else "private",
            "journal_ids": [record_id] if record_id else [],
        },
        f"\n# {topic_name}\n\n{update_text or '내용을 입력하세요.'}\n",
    )
