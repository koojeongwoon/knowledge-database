import fnmatch
import posixpath
from typing import List, Optional

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from botocore.config import Config
from src.core.config import settings

from src.core.storage.base import BaseStorageManager


def _storage_error(exc, message):
    code = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
    if code in ("403", "AccessDenied", "Forbidden", "InvalidAccessKeyId", "SignatureDoesNotMatch"):
        return PermissionError("저장소의 접근 권한을 확인해 주세요.")
    return ConnectionError(message)


class S3StorageManager(BaseStorageManager):
    def __init__(self, endpoint_url: str, access_key_id: str, secret_access_key: str, bucket_name: str):
        self.endpoint_url = endpoint_url
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.bucket_name = bucket_name

        # boto3 S3 클라이언트 초기화
        # Each concurrently constructed manager owns its Boto3 session.
        self.s3_client = boto3.session.Session().client(
            "s3",
            endpoint_url=self.endpoint_url,
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            config=Config(connect_timeout=settings.s3_connect_timeout_seconds,
                          read_timeout=settings.s3_read_timeout_seconds,
                          max_pool_connections=settings.s3_max_connections,
                          retries={"mode": "standard", "max_attempts": 3}),
        )

    def _normalize_key(self, path: str) -> str:
        # 윈도우 스타일 백슬래시를 S3 슬래시로 변경하고, 맨 앞의 슬래시 제거
        key = path.replace("\\", "/")
        if key.startswith("/"):
            key = key[1:]
        return key

    def exists(self, path: str) -> bool:
        key = self._normalize_key(path)
        try:
            self.s3_client.head_object(Bucket=self.bucket_name, Key=key)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
                raise _storage_error(e, "저장소에서 파일 상태를 확인할 수 없습니다.") from e
            # A partial list or failed read must never be treated as a deletion.
            try:
                return bool(
                    self.s3_client.list_objects_v2(
                        Bucket=self.bucket_name,
                        Prefix=key + "/",
                        MaxKeys=1,
                    ).get("Contents")
                )
            except (ClientError, BotoCoreError) as exc:
                raise _storage_error(exc, "저장소 목록을 확인할 수 없습니다.") from exc
        except BotoCoreError as exc:
            raise ConnectionError("저장소에서 파일 상태를 확인할 수 없습니다.") from exc

    def read_version(self, path: str) -> tuple[str, str]:
        key = self._normalize_key(path)
        try:
            result = self.s3_client.get_object(Bucket=self.bucket_name, Key=key)
            return result["Body"].read().decode("utf-8"), result["ETag"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                raise FileNotFoundError(key) from exc
            raise _storage_error(exc, "저장소에서 문서를 읽을 수 없습니다.") from exc
        except BotoCoreError as exc:
            raise ConnectionError("저장소에서 문서를 읽을 수 없습니다.") from exc

    def write_version(self, path: str, text: str, etag: str | None) -> str | None:
        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            result = self.s3_client.put_object(
                Bucket=self.bucket_name,
                Key=self._normalize_key(path),
                Body=text.encode("utf-8"),
                ContentType="text/markdown",
                **condition,
            )
            return result.get("ETag")
        except ClientError as exc:
            if exc.response["Error"]["Code"] in (
                "409",
                "412",
                "ConditionalRequestConflict",
                "PreconditionFailed",
            ):
                from src.core.storage.versions import WriteConflict

                raise WriteConflict("다른 변경이 먼저 저장됐습니다. 최신 내용과 비교해 주세요.") from exc
            raise _storage_error(exc, "저장소에 변경을 기록할 수 없습니다.") from exc
        except BotoCoreError as exc:
            raise ConnectionError("저장소에 변경을 기록할 수 없습니다.") from exc

    def read_text(self, path: str) -> str:
        key = self._normalize_key(path)
        try:
            response = self.s3_client.get_object(Bucket=self.bucket_name, Key=key)
            return response["Body"].read().decode("utf-8")
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                raise FileNotFoundError(key) from e
            raise _storage_error(e, "저장소에서 문서를 읽을 수 없습니다.") from e
        except BotoCoreError as exc:
            raise ConnectionError("저장소에서 문서를 읽을 수 없습니다.") from exc

    def write_text(self, path: str, content: str) -> None:
        key = self._normalize_key(path)
        self.s3_client.put_object(
            Bucket=self.bucket_name, Key=key, Body=content.encode("utf-8"), ContentType="text/markdown"
        )

    def read_bytes(self, path: str) -> bytes:
        key = self._normalize_key(path)
        try:
            response = self.s3_client.get_object(Bucket=self.bucket_name, Key=key)
            return response["Body"].read()
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                raise FileNotFoundError(key) from e
            raise _storage_error(e, "저장소에서 자료를 읽을 수 없습니다.") from e
        except BotoCoreError as exc:
            raise ConnectionError("저장소에서 자료를 읽을 수 없습니다.") from exc

    def create_bytes(self, path: str, content: bytes):
        try:
            self.s3_client.put_object(
                Bucket=self.bucket_name,
                Key=self._normalize_key(path),
                Body=content,
                ContentType="application/octet-stream",
                IfNoneMatch="*",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] in (
                "409",
                "412",
                "ConditionalRequestConflict",
                "PreconditionFailed",
            ):
                from src.core.storage.versions import WriteConflict

                raise WriteConflict("원본이 이미 존재합니다. 복구 대상을 다시 확인하세요.") from exc
            raise _storage_error(exc, "저장소에 복구 파일을 기록할 수 없습니다.") from exc
        except BotoCoreError as exc:
            raise ConnectionError("저장소에 복구 파일을 기록할 수 없습니다.") from exc

    def write_bytes(self, path: str, content: bytes, content_type: Optional[str] = None) -> None:
        key = self._normalize_key(path)
        self.s3_client.put_object(
            Bucket=self.bucket_name,
            Key=key,
            Body=content,
            ContentType=content_type or "application/octet-stream",
        )

    def list_files(self, target_dir: str, pattern: str = "*.md") -> List[str]:
        prefix = self._normalize_key(target_dir)
        if prefix and not prefix.endswith("/"):
            prefix = prefix + "/"

        files = []
        paginator = self.s3_client.get_paginator("list_objects_v2")

        try:
            for page in paginator.paginate(Bucket=self.bucket_name, Prefix=prefix):
                if "Contents" in page:
                    for obj in page["Contents"]:
                        key = obj["Key"]
                        # 디렉토리 플레이스홀더 오브젝트(끝이 /로 끝나는 객체)는 스킵
                        if key.endswith("/"):
                            continue

                        # 패턴 대조 (예: glob *.md 형태)
                        filename = posixpath.basename(key)
                        if fnmatch.fnmatch(filename, pattern):
                            files.append(key)
        except Exception as e:
            raise _storage_error(e, "저장소 목록을 모두 가져오지 못했습니다.") from e

        return files

    def copy_file(self, src_path: str, dest_path: str) -> None:
        dest_key = self._normalize_key(dest_path)

        src_key = self._normalize_key(src_path)
        copy_source = {"Bucket": self.bucket_name, "Key": src_key}
        try:
            self.s3_client.copy_object(CopySource=copy_source, Bucket=self.bucket_name, Key=dest_key)
        except ClientError as e:
            if e.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                raise FileNotFoundError(src_key) from e
            raise _storage_error(e, "저장소의 자료를 복사할 수 없습니다.") from e

    def delete_created(self, path: str, etag: str | None) -> None:
        """Undo only this object, provided no other writer has since replaced it."""
        if not etag:
            raise ValueError("저장한 파일의 버전을 확인할 수 없습니다.")
        self.s3_client.delete_object(Bucket=self.bucket_name, Key=self._normalize_key(path), IfMatch=etag)

    def delete_file(self, path: str) -> None:
        key = self._normalize_key(path)
        try:
            # 단일 파일 삭제
            self.s3_client.delete_object(Bucket=self.bucket_name, Key=key)

            # 가상 디렉토리 삭제 지원 (해당 경로를 prefix로 가지는 모든 객체 일괄 삭제)
            paginator = self.s3_client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket_name, Prefix=key + "/"):
                if "Contents" in page:
                    delete_keys = [{"Key": obj["Key"]} for obj in page["Contents"]]
                    if delete_keys:
                        self.s3_client.delete_objects(
                            Bucket=self.bucket_name, Delete={"Objects": delete_keys}
                        )
        except Exception as e:
            raise _storage_error(e, "저장소 자료를 정리하지 못했습니다.") from e

    def makedirs(self, path: str) -> None:
        # S3는 디렉토리가 가상 개념이므로 생성 처리가 불필요합니다.
        pass
