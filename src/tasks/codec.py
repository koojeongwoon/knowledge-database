"""Purpose-separated encryption of bounded task arguments and results."""
import base64
import hmac
import json

from cryptography.fernet import Fernet

from src.tasks.domain import Identity


class TaskCodec:
    def __init__(self, master: str):
        if not master:
            raise ValueError("A persistent application key is required")
        self._key = hmac.digest(master.encode(), b"knowledge/mcp/tasks/v1", "sha256")

    def _cipher(self, identity: Identity, purpose: str) -> Fernet:
        scope = json.dumps([identity.owner, str(identity.task_id), identity.tool, purpose]).encode()
        return Fernet(base64.urlsafe_b64encode(hmac.digest(self._key, scope, "sha256")))

    def seal(self, identity: Identity, purpose: str, data: dict, limit: int) -> bytes:
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(raw) > limit:
            raise ValueError("Task payload too large")
        return self._cipher(identity, purpose).encrypt(raw)

    def open(self, identity: Identity, purpose: str, sealed: bytes) -> dict:
        return json.loads(self._cipher(identity, purpose).decrypt(sealed))
