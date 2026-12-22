from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from carrier_compliance.aws.clients import call
from carrier_compliance.core.errors import ReadingFailedError

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

MAX_BYTES = 10 * 1024 * 1024
UPLOAD_EXPIRES_S = 900
PREFIX = "certificates/"
_CONTENT_TYPE = "application/pdf"


@dataclass(frozen=True, slots=True)
class UploadForm:
    """What the client posts to S3, with the file as the last field."""

    url: str
    fields: dict[str, str]
    max_bytes: int
    expires_in_s: int


@dataclass(frozen=True, slots=True)
class DocumentKey:
    broker_id: UUID
    certificate_id: UUID

    def __str__(self) -> str:
        return f"{PREFIX}{self.broker_id}/{self.certificate_id}.pdf"

    @classmethod
    def parse(cls, key: str) -> "DocumentKey":
        try:
            broker_id, name = key.removeprefix(PREFIX).split("/")
            return cls(UUID(broker_id), UUID(name.removesuffix(".pdf")))
        except ValueError as error:
            raise ReadingFailedError(f"not a certificate's key: {key}") from error


class DocumentStore:
    def __init__(self, client: "S3Client", bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    async def upload_form(self, key: DocumentKey) -> UploadForm:
        """The file goes from the client straight to S3, so it never passes through the API.
        S3 itself enforces the key, the size and the type that are signed here."""
        form = await call(
            self._client.generate_presigned_post,
            Bucket=self._bucket,
            Key=str(key),
            Fields={"Content-Type": _CONTENT_TYPE},
            Conditions=[
                {"Content-Type": _CONTENT_TYPE},
                ["content-length-range", 1, MAX_BYTES],
            ],
            ExpiresIn=UPLOAD_EXPIRES_S,
        )
        return UploadForm(form["url"], form["fields"], MAX_BYTES, UPLOAD_EXPIRES_S)

    async def newest_version(self, key: DocumentKey) -> str:
        found = await call(self._client.head_object, Bucket=self._bucket, Key=str(key))
        return found["VersionId"]

    async def fetch(self, key: DocumentKey, version: str) -> bytes:
        """One exact version. The upload form can be used again until it expires, and what was
        read has to stay what was uploaded first."""

        def read() -> bytes:
            answer = self._client.get_object(Bucket=self._bucket, Key=str(key), VersionId=version)
            if answer["ContentLength"] > MAX_BYTES:
                raise ReadingFailedError("the file is larger than an upload may be")
            return answer["Body"].read()

        return await call(read)
