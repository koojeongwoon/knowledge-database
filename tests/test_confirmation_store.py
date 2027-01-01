"""Set ELICITATION_TEST_REDIS to an isolated Redis instance for the atomicity test."""
import os
from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex
from unittest.mock import Mock

import pytest
import redis

from src.core.cache.confirmations import RedisConfirmationStore, _keys


def test_cache_failure_does_not_allow_replay_or_log_user_details(caplog):
    client = Mock()
    client.eval.side_effect = redis.ConnectionError("credentials-hidden")
    store = RedisConfirmationStore(client)
    assert not store.issue("private-user", "private-ticket", "fingerprint", 300)
    assert store.consume("private-user", "private-ticket") is None
    assert "private-user" not in caplog.text and "private-ticket" not in caplog.text
    assert "credentials-hidden" not in caplog.text


@pytest.mark.skipif(not os.getenv("ELICITATION_TEST_REDIS"), reason="requires isolated Redis")
def test_redis_caps_unanswered_forms_and_consumes_once():
    owner, other = token_hex(16), token_hex(16)
    tickets = [token_hex(24) for _ in range(9)]
    digest = token_hex(32)
    with redis.Redis.from_url(os.environ["ELICITATION_TEST_REDIS"], decode_responses=True) as client:
        store = RedisConfirmationStore(client)
        try:
            for ticket in tickets[:8]:
                assert store.issue(owner, ticket, digest, 300)
            assert not store.issue(owner, tickets[8], digest, 300)
            assert store.consume(other, tickets[0]) is None
            key = _keys(owner, tickets[0])[0]
            assert tickets[0] not in key and owner not in key
            assert client.get(key) == digest and 0 < client.ttl(key) <= 300
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: store.consume(owner, tickets[0]), range(8)))
            assert results.count(digest) == 1 and results.count(None) == 7
            assert store.issue(owner, tickets[8], digest, 300)
            client.pexpire(_keys(owner, tickets[8])[0], 0)
            assert store.consume(owner, tickets[8]) is None
        finally:
            for ticket in tickets:
                store.consume(owner, ticket)
