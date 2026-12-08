"""Give the website a short-lived signature for a public release APK."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from core.aliyun import AliyunCredentialsError
from core.oss import OssClient, OssError, cached_credentials

router = APIRouter(prefix="/api/downloads/android")
_apk_pattern = r"^BossIP-[0-9]+\.[0-9]+\.[0-9]+-[1-9][0-9]*\.apk$"


@router.get("/authorization")
async def android_apk_authorization(
    filename: Annotated[str, Query(pattern=_apk_pattern, max_length=64)],
    response: Response,
) -> dict:
    try:
        creds = cached_credentials()
        oss = OssClient(
            "bossip-app-releases-sh", "cn-shanghai", "oss-cn-shanghai.aliyuncs.com",
            creds["access_key_id"], creds["access_key_secret"], security_token=creds.get("security_token"),
        )
        key = f"android/{filename}"
        acl = await oss.object_acl(key, internal=True)
    except (AliyunCredentialsError, OssError):
        raise HTTPException(503, "Android download temporarily unavailable") from None
    if acl != "public-read":
        raise HTTPException(404, "Android release unavailable")

    response.headers["Cache-Control"] = "no-store"
    return {"url": f"https://{oss.host}/{key}", "headers": oss.signed_get_headers_v4(key)}
