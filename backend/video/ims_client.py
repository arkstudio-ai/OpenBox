"""Aliyun IMS (智能媒体服务) cloud-editing calls, over the generic RPC client.

Two operations are all composition needs: ``SubmitMediaProducingJob`` and
``GetMediaProducingJob``. They go through ``alibabacloud_tea_openapi``'s
generic ``call_api`` rather than the generated ICE SDK, because that SDK
requires ``tea-openapi>=0.4.5`` and this deployment pins ``<0.4.0`` for the
Wuying integration (see pyproject). The wire shape is what the generated SDK
sends: RPC style, parameters in the query string, JSON back.

Credentials come from ``core.aliyun.load_credentials`` — the same chain the
desktop fleet uses. Tests replace ``_rpc``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.log import create_logger

log = create_logger("video.ims")

API_VERSION = "2020-11-09"

#: IMS job states that mean "still working". Anything else that is not
#: Success/Failed is treated as running too, so a new intermediate state
#: cannot strand a job as failed.
_RUNNING = {"Init", "Queuing", "Processing"}


class ImsError(Exception):
    """A refusal or failure IMS reported; safe to show (no URLs, no keys)."""

    public_message = True

    def __init__(self, code: str, message: str, status_code=None):
        self.status_code = status_code
        self.code = code
        super().__init__(f"IMS {code}: {message[:300]}")


class ImsNotActivated(ImsError):
    """403 Forbidden from IMS = the service is not activated for this account."""


def submission_refused(exc: Exception) -> bool:
    """Only definite client/configuration refusals permit a new paid submit."""
    if not isinstance(exc, ImsError):
        return False
    return (isinstance(exc, ImsNotActivated) or exc.code == "NotConfigured"
            or str(exc.status_code) in {"400", "401", "403", "404", "413", "422"})


@dataclass(frozen=True)
class ImsJobState:
    job_id: str
    status: str            # OpenBox status: in_progress | completed | failed
    raw_status: str        # IMS Status as returned
    media_url: str | None
    duration_sec: float | None
    code: str | None
    message: str | None


def _endpoint(region: str) -> str:
    from core.config import get_config

    override = (get_config().video_compose.endpoint or "").strip()
    return override or f"ice.{region}.aliyuncs.com"


def _region() -> str:
    from core.config import get_config

    config = get_config()
    return (config.video_compose.region or config.oss_region or "").strip()


async def _rpc(action: str, params: dict[str, str]) -> dict[str, Any]:
    """One RPC-style call. Replaced in tests."""
    from alibabacloud_tea_openapi import models as open_api_models
    from alibabacloud_tea_openapi.client import Client
    from alibabacloud_tea_util import models as util_models

    from core.aliyun import load_credentials

    creds = load_credentials()
    region = _region()
    if not region:
        raise ImsError("NotConfigured", "no IMS region: set video_compose.region in openbox.json or OSS_REGION")
    client = Client(open_api_models.Config(
        access_key_id=creds["access_key_id"],
        access_key_secret=creds["access_key_secret"],
        security_token=creds.get("security_token"),
        endpoint=_endpoint(region),
        region_id=region,
    ))
    call = open_api_models.Params(
        action=action, version=API_VERSION, protocol="HTTPS", pathname="/", method="POST",
        auth_type="AK", style="RPC", req_body_type="formData", body_type="json",
    )
    request = open_api_models.OpenApiRequest(query={k: v for k, v in params.items() if v is not None})
    runtime = util_models.RuntimeOptions(read_timeout=30_000, connect_timeout=10_000)
    try:
        from trajectory.capture import capture_service_dispatch, observe_service_response
        if action == "SubmitMediaProducingJob":
            async with capture_service_dispatch(purpose="media_composition", provider="aliyun_ims", model="ims",
                    operation=action, body=request.query, profile="media_composition",
                    capture_level="adapter_input") as capture:
                response = await client.call_api_async(call, request, runtime)
                body = response.get("body") if isinstance(response, dict) else None
                await capture.chunk({"response": {"output": body if isinstance(body, dict) else response}})
        else:
            response = await client.call_api_async(call, request, runtime)
            body = response.get("body") if isinstance(response, dict) else None
            await observe_service_response(body if isinstance(body, dict) else response, operation=action)
    except Exception as exc:  # TeaException carries code/message/statusCode
        from question.runtime import RunRevoked
        if isinstance(exc, RunRevoked):
            raise
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        message = str(getattr(exc, "message", "") or exc)
        status_code = getattr(exc, "statusCode", None) or getattr(getattr(exc, "data", None) or {}, "get", lambda *_: None)("statusCode")
        log.warning(f"IMS {action} failed: {code} (http {status_code})")
        if code == "Forbidden" or status_code == 403:
            raise ImsNotActivated("Forbidden", "IMS is not activated or not authorised for this account") from exc
        raise ImsError(code, message, status_code) from exc
    body = response.get("body") if isinstance(response, dict) else None
    return body if isinstance(body, dict) else (response or {})


async def submit_media_producing_job(
    *, timeline: str, output_media_config: str, client_token: str, user_data: str | None = None,
) -> str:
    """Submit a compiled job; returns the IMS JobId."""
    params = {
        "Timeline": timeline,
        "OutputMediaTarget": "oss-object",
        "OutputMediaConfig": output_media_config,
        "ClientToken": client_token,
        "Source": "OpenAPI",
        "UserData": user_data,
    }
    body = await _rpc("SubmitMediaProducingJob", params)
    job_id = str(body.get("JobId") or "")
    if not job_id:
        raise ImsError("NoJobId", "submit returned no JobId")
    return job_id


async def get_media_producing_job(job_id: str) -> ImsJobState:
    body = await _rpc("GetMediaProducingJob", {"JobId": job_id})
    job = body.get("MediaProducingJob") if isinstance(body, dict) else None
    if not isinstance(job, dict):
        raise ImsError("BadResponse", "GetMediaProducingJob returned no job")
    raw = str(job.get("Status") or "")
    if raw == "Success":
        status = "completed"
    elif raw == "Failed":
        status = "failed"
    else:
        status = "in_progress"
    duration = job.get("Duration")
    return ImsJobState(
        job_id=job_id,
        status=status,
        raw_status=raw,
        media_url=job.get("MediaURL") or None,
        duration_sec=float(duration) if isinstance(duration, (int, float)) else None,
        code=(job.get("Code") or None),
        message=(job.get("Message") or None),
    )


async def list_public_bgm(page_size: int = 100) -> list[dict[str, Any]]:
    """IMS's public music library (``BusinessType=bgm``), every page, as the raw MediaInfos."""
    items: list[dict[str, Any]] = []
    for page in range(1, 11):
        body = await _rpc("ListPublicMediaBasicInfos", {
            "BusinessType": "bgm", "PageNo": str(page), "PageSize": str(page_size),
            "IncludeFileBasicInfo": "true",
        })
        batch = body.get("MediaInfos") if isinstance(body, dict) else None
        if not isinstance(batch, list) or not batch:
            break
        items.extend(item for item in batch if isinstance(item, dict))
        total = body.get("TotalCount")
        if len(batch) < page_size or (isinstance(total, int) and len(items) >= total):
            break
    return items


def _matches_receipt(row, job_id, output_url):
    """Correlate the server-issued UserData and the specific reserved OSS object."""
    import json
    from urllib.parse import urlsplit

    data = row.get("UserData")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return False
    expected, observed = urlsplit(output_url), urlsplit(str(row.get("MediaURL") or ""))
    return (isinstance(data, dict) and data.get("openbox_job") == job_id
            and bool(expected.hostname and expected.path)
            and (expected.hostname, expected.path) == (observed.hostname, observed.path))


async def find_receipt(job, *, task_id=None):
    """Read-only IMS lookup. Missing, conflicting or truncated evidence stays unresolved."""
    from datetime import timedelta, timezone

    output_url = ((job.request_data or {}).get("output_media_config") or {}).get("MediaURL")
    if not output_url:
        return None
    if getattr(job, "output_asset_id", None):
        from urllib.parse import urlsplit

        from db.base import get_db_session
        from db.models.file_asset import FileAsset

        async with get_db_session(read_only=True) as db:
            asset = await db.get(FileAsset, job.output_asset_id)
        if not asset or asset.user_id != job.user_id or asset.session_id != job.session_id:
            return None
        if asset.watermark:
            # The job projection deliberately stores only public paths. The
            # owned output reservation supplies the provider's private target.
            output_url = urlsplit(output_url)._replace(
                path="/" + asset.watermark["original_key"], query="", fragment="",
            ).geturl()
    if task_id:
        result = await _rpc("GetMediaProducingJob", {"JobId": task_id})
        row = result.get("MediaProducingJob") or {}
        return task_id if row.get("JobId") == task_id and _matches_receipt(row, job.id, output_url) else None
    created = job.started_at or job.created_at
    created = created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created.astimezone(timezone.utc)
    params = {"MaxResults": "100", "StartTime": (created - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
              "EndTime": (created + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    matches = set()
    for _ in range(10):
        result = await _rpc("ListMediaProducingJobs", params)
        for row in result.get("MediaProducingJobList") or []:
            if row.get("JobId") and _matches_receipt(row, job.id, output_url):
                matches.add(row["JobId"])
        token = result.get("NextToken")
        if not token:
            return matches.pop() if len(matches) == 1 else None
        params["NextToken"] = token
    return None
