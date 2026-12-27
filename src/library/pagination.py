"""Stateless navigation. A cursor is only a position, never an access grant."""

import base64
import hmac
import json
import os
import secrets
from dataclasses import dataclass, field

# Local instances can run without login configuration. Deployments use the
# session secret shared by all web replicas, including during rolling updates.
_LOCAL_KEY = secrets.token_bytes(32)
_INVALID = "검색 조건이나 결과가 달라졌습니다. 첫 페이지부터 다시 검색해 주세요."


def _key(context):
    master = os.getenv("SESSION_ENCRYPTION_KEY", "").strip() or os.getenv("SETTINGS_ENCRYPTION_KEY", "").strip()
    binding = json.dumps(context, ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.digest(master.encode() or _LOCAL_KEY, b"knowledge/catalog/v1\0" + binding, "sha256")


@dataclass(frozen=True)
class Page:
    size: int
    number: int
    signing_key: bytes = field(repr=False)
    anchor: tuple | None = None
    backwards: bool = False

    @classmethod
    def parse(cls, *, size, page, cursor, context):
        key = _key([size, *context])
        if cursor is None:
            return cls(size, page or 1, key)
        if page is not None or len(cursor) > 4096:
            raise ValueError(_INVALID)
        try:
            data = base64.b64decode(cursor, altchars=b"-_", validate=True)
            if base64.urlsafe_b64encode(data).decode() != cursor:
                raise ValueError(_INVALID)
            tag, raw = data[:32], data[32:]
            if not hmac.compare_digest(tag, hmac.digest(key, raw, "sha256")):
                raise ValueError(_INVALID)
            number, backwards, anchor = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise ValueError(_INVALID) from exc
        return cls(size, number, key, tuple(anchor), backwards)

    @property
    def offset(self):
        # Older bookmarks can enter at an explicit page number. Subsequent
        # navigation always seeks, including a return to page one.
        return 0 if self.anchor is not None else (self.number - 1) * self.size

    @property
    def take(self):
        return self.offset + self.size + 1

    def _cursor(self, position, backwards):
        number = self.number + (-1 if backwards else 1)
        raw = json.dumps([number, backwards, position], ensure_ascii=False, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(hmac.digest(self.signing_key, raw, "sha256") + raw).decode()

    def results(self, rows, position, total=None):
        extra = len(rows) > self.size
        items = rows[:self.size]
        if self.backwards:
            items.reverse()
        before = self.number > 1 and (extra or not self.backwards)
        after = self.backwards or extra
        if total is None and not before and not after:
            total = len(items)
        return {
            "items": items, "size": self.size, "page": self.number, "total": total,
            "next_cursor": self._cursor(position(items[-1]), False) if items and after else None,
            "prev_cursor": self._cursor(position(items[0]), True) if items and before else None,
        }
