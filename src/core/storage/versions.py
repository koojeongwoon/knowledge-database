"""Compare-and-set operations on the owner's Markdown storage."""

from hashlib import sha256


class WriteConflict(ValueError):
    """The version the user saw is no longer current."""


def content_hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def read_version(storage, path: str) -> tuple[str, str]:
    if hasattr(type(storage), "read_version"):
        return storage.read_version(path)
    text = storage.read_text(path)
    return text, content_hash(text)


def write_version(storage, path: str, text: str, etag: str | None = None) -> str | None:
    if hasattr(type(storage), "write_version"):
        return storage.write_version(path, text, etag)
    # Single-process storage adapters without object versioning.
    current = content_hash(storage.read_text(path)) if storage.exists(path) else None
    if current != etag:
        raise WriteConflict("문서가 변경되었습니다. 다시 확인해 주세요.")
    storage.write_text(path, text)
    return content_hash(text)
