"""AWS S3 uploads using the shared worker pool."""
from .credentials import UploadSession
from .storage import PART_SIZE, BaseOssClient


class AwsOssClient(BaseOssClient):
    def __init__(
        self, bucket="eu-coros", service="aws", v=2, *,
        access_token: str | None = None, region_id: int = 3,
    ):
        super().__init__(bucket, service, v, access_token=access_token, region_id=region_id)

    def _close_session(self, session: UploadSession) -> None:
        session.client.close()

    def initClient(self) -> UploadSession:
        import boto3
        from botocore.config import Config

        credentials = self._fetch_credentials()
        self.client = boto3.client(
            "s3",
            region_name=credentials["Region"],
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
            config=Config(
                connect_timeout=10, read_timeout=30, max_pool_connections=8,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )
        return UploadSession(self.bucket, self.client)

    def _upload(self, session: UploadSession, filePath: str, fileName: str) -> str:
        from boto3.s3.transfer import TransferConfig

        config = TransferConfig(
            multipart_threshold=PART_SIZE,
            max_concurrency=1,
            multipart_chunksize=PART_SIZE,
            use_threads=False,
        )
        object_key = f"fit_zip/{fileName}"
        session.client.upload_file(filePath, Bucket=session.bucket, Key=object_key, Config=config)
        return object_key
