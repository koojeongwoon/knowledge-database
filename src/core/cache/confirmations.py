"""Bounded, single-use MCP confirmation tickets on the existing cache pool."""
import hashlib
import logging

import redis

from src.core.cache.factory import WikiCacheManager

logger = logging.getLogger("knowledge.confirmation")

# Redis supplies time so multiple processes share the same admission window.
# Never persist the question, arguments, answer or principal in this store.
_ISSUE = """
local t = redis.call('TIME')
local now = tonumber(t[1])*1000 + math.floor(tonumber(t[2])/1000)
local ttl = tonumber(ARGV[2])*1000
for i=2,3 do redis.call('ZREMRANGEBYSCORE',KEYS[i],'-inf',now) end
if redis.call('ZCARD',KEYS[2])>=128 or redis.call('ZCARD',KEYS[3])>=8 then return 0 end
if not redis.call('SET',KEYS[1],ARGV[1],'NX','PX',ttl) then return 0 end
for i=2,3 do
    redis.call('ZADD',KEYS[i],now+ttl,KEYS[1])
    redis.call('PEXPIRE',KEYS[i],ttl+1000)
end
return 1
"""
_CONSUME = """
local value = redis.call('GETDEL',KEYS[1])
for i=2,3 do redis.call('ZREM',KEYS[i],KEYS[1]) end
return value
"""


def _keys(owner: str, nonce: str) -> tuple[str, str, str]:
    namespace = "knowledge:{confirm}:v1:"
    principal = hashlib.sha256(owner.encode()).hexdigest()
    ticket = hashlib.sha256((principal + nonce).encode()).hexdigest()
    return namespace + ticket, namespace + "all", namespace + "owner:" + principal


class RedisConfirmationStore:
    def __init__(self, client: redis.Redis):
        self.client = client

    def issue(self, owner: str, nonce: str, digest: str, ttl: int) -> bool:
        try:
            return self.client.eval(_ISSUE, 3, *_keys(owner, nonce), digest, ttl) == 1
        except redis.RedisError:
            logger.warning("Could not reserve a confirmation ticket")
            return False

    def consume(self, owner: str, nonce: str) -> str | None:
        try:
            return self.client.eval(_CONSUME, 3, *_keys(owner, nonce))
        except redis.RedisError:
            logger.warning("Could not consume a confirmation ticket")
            return None


def confirmation_store() -> RedisConfirmationStore:
    return RedisConfirmationStore(WikiCacheManager().client)
