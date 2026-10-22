from coros.sts_config import STS_CONFIG


def create_storage_client(coros_client):
    region_id = coros_client.regionId
    if region_id == 2:
        from .ali_oss_client import AliOssClient
        client_class = AliOssClient
    elif region_id in (1, 3):
        from .aws_oss_client import AwsOssClient
        client_class = AwsOssClient
    else:
        raise ValueError("Unsupported COROS region.")
    config = STS_CONFIG[region_id]
    return client_class(bucket=config["bucket"], service=config["service"],
                        access_token=coros_client.accessToken, region_id=region_id)
