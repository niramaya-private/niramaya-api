import asyncio
import logging
from functools import lru_cache

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.config import get_settings

log = logging.getLogger("niramaya.storage")


@lru_cache
def client():
    s = get_settings()
    return boto3.client("s3", region_name=s.aws_region, endpoint_url=s.s3_endpoint_url,
                        config=Config(connect_timeout=3, read_timeout=8, retries={"max_attempts": 2},
                                      s3={"addressing_style": "path" if s.s3_endpoint_url else "auto"}))


async def ping() -> None:
    await asyncio.to_thread(client().head_bucket, Bucket=get_settings().s3_bucket)


async def ensure_bucket() -> None:
    """Only creates the bucket for local MinIO. On AWS, Terraform owns the bucket."""
    s = get_settings()
    if not s.s3_endpoint_url:
        return
    try:
        await asyncio.to_thread(client().head_bucket, Bucket=s.s3_bucket)
    except ClientError:
        try:
            await asyncio.to_thread(client().create_bucket, Bucket=s.s3_bucket)
            log.info("created bucket %s", s.s3_bucket)
        except Exception as exc:
            log.warning("could not create bucket: %s", type(exc).__name__)
    except Exception as exc:
        log.warning("storage not reachable at startup: %s", type(exc).__name__)
