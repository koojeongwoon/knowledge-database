"""Object storage boundary tests. Never contact a real bucket."""

import os
from io import BytesIO
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from src.core.config import current_user_config
from src.core.storage.s3 import S3StorageManager
from src.core.storage.versions import WriteConflict, read_version, write_version
from src.retrieval.infrastructure.retrieval_repository import (
    PostgresRetrievalRepository,
)
from src.wiki.domain.parser import parse_markdown_content, split_metadata


@pytest.fixture
def storage():
    manager = S3StorageManager.__new__(S3StorageManager)
    manager.bucket_name = "disposable"
    manager.s3_client = Mock()
    return manager


def failure(code):
    return ClientError({"Error": {"Code": code}}, "test")


@pytest.mark.parametrize(
    "code,expected",
    [
        ("503", ConnectionError),
        ("SlowDown", ConnectionError),
        ("403", PermissionError),
        ("AccessDenied", PermissionError),
    ],
)
def test_storage_errors_are_not_missing_objects(storage, code, expected):
    client = storage.s3_client
    client.head_object.side_effect = client.get_object.side_effect = failure(code)
    with pytest.raises(expected):
        storage.exists("topics/a.md")
    client.list_objects_v2.assert_not_called()
    for method in [storage.read_text, storage.read_version, storage.read_bytes]:
        with pytest.raises(expected):
            method("topics/a.md")


def test_only_verified_missing_files_are_reported_missing(storage):
    client = storage.s3_client
    client.head_object.side_effect = failure("404")
    client.list_objects_v2.return_value = {}
    assert not storage.exists("qa/gone.md")
    client.list_objects_v2.side_effect = EndpointConnectionError(endpoint_url="https://storage.invalid")
    with pytest.raises(ConnectionError):
        storage.exists("qa/gone.md")


def test_interrupted_storage_listing_does_not_return_partial_results(storage):
    def interrupted(**_kwargs):
        yield {"Contents": [{"Key": "topics/a.md"}]}
        raise failure("SlowDown")

    storage.s3_client.get_paginator.return_value.paginate.side_effect = interrupted
    with pytest.raises(ConnectionError):
        storage.list_files("topics")


def test_creates_updates_and_cleanup_are_conditional(storage):
    client = storage.s3_client
    client.get_object.return_value = {"Body": BytesIO(b"old"), "ETag": '"before"'}
    client.put_object.return_value = {"ETag": '"after"'}
    path = "topics/a.md"
    assert write_version(storage, path, "a") == '"after"'
    assert client.put_object.call_args.kwargs["IfNoneMatch"] == "*"
    before, etag = read_version(storage, path)
    assert before == "old"
    version = write_version(storage, path, "b", etag)
    assert client.put_object.call_args.kwargs["IfMatch"] == '"before"'
    assert "IfNoneMatch" not in client.put_object.call_args.kwargs
    storage.delete_created(path, version)
    client.delete_object.assert_called_once_with(Bucket="disposable", Key=path, IfMatch='"after"')
    client.get_paginator.assert_not_called()
    with pytest.raises(ValueError):
        storage.delete_created(path, None)
    client.delete_object.assert_called_once()


@pytest.mark.parametrize("code", ["412", "ConditionalRequestConflict", "PreconditionFailed"])
def test_conflicts_cannot_trigger_unconditional_retries(storage, code):
    client = storage.s3_client
    client.put_object.side_effect = failure(code)
    with pytest.raises(WriteConflict):
        write_version(storage, "qa/a.md", "change", '"old"')
    client.put_object.assert_called_once()


@pytest.mark.parametrize("header", ["---\ntitle: X\n", "---\ntitle: [\n---\n", "---\n[]\n---\n"])
def test_invalid_metadata_remains_readable_without_automatic_rewrite(header):
    with pytest.raises(ValueError):
        split_metadata(header + "본문")
    assert "본문" in parse_markdown_content(header + "본문")["body"]


@pytest.mark.parametrize("owner", ["SYSTEM", "", None])
def test_missing_owner_cannot_search_a_shared_system_namespace(owner):
    db = Mock()
    token = current_user_config.set({"user_id": owner})
    try:
        with pytest.raises(ValueError):
            PostgresRetrievalRepository(db).keyword_search("결제")
        db.cursor.assert_not_called()
    finally:
        current_user_config.reset(token)


def test_conditional_headers_reach_the_sdk_transport(monkeypatch):
    """Exercise botocore validation and HTTP serialization without contacting a bucket."""
    from botocore.awsrequest import AWSResponse
    from botocore.httpsession import URLLib3Session

    sent = []

    def send(_session, request):
        sent.append((request.method, request.headers.get("If-Match"), request.headers.get("If-None-Match")))
        body = Mock()
        if len(sent) == 3:
            body.stream.return_value = [b"<Error><Code>PreconditionFailed</Code></Error>"]
            return AWSResponse(request.url, 412, {}, body)
        body.stream.return_value = []
        return AWSResponse(request.url, 200, {"etag": '"rev%d"' % len(sent)}, body)

    monkeypatch.setattr(URLLib3Session, "send", send)
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    storage = S3StorageManager("https://example.invalid", "demo-access", "demo-secret", "disposable")
    path = "topics/저장 검증.md"
    etag = write_version(storage, path, "첫 번째")
    updated = write_version(storage, path, "두 번째", etag)
    with pytest.raises(WriteConflict):
        write_version(storage, path, "다른 탭", etag)
    storage.delete_created(path, updated)
    storage.create_bytes("qa/assets/asset.bin", b"asset")
    assert sent == [
        ("PUT", None, b"*"),
        ("PUT", b'"rev1"', None),
        ("PUT", b'"rev1"', None),
        ("DELETE", b'"rev2"', None),
        ("PUT", None, b"*"),
    ]
