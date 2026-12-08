from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import android_downloads
from core.oss import OssClient, OssError


def test_android_authorization_only_signs_public_release_objects(monkeypatch):
    apk = "BossIP-1.2.20-147.apk"
    monkeypatch.setattr(android_downloads, "cached_credentials",
                        lambda: {"access_key_id": "test-id", "access_key_secret": "test-secret"})
    acl = AsyncMock(return_value="public-read")
    monkeypatch.setattr(OssClient, "object_acl", acl)
    app = FastAPI()
    app.include_router(android_downloads.router)
    client = TestClient(app)
    path = "/api/downloads/android/authorization"

    for invalid in ("../private.apk", "BossIP-1.2.20-147.apk\n", "BossIP-1.2.20-147.zip"):
        assert client.get(path, params={"filename": invalid}).status_code == 422
    acl.assert_not_called()

    response = client.get(path, params={"filename": apk})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["url"] == f"https://bossip-app-releases-sh.oss-cn-shanghai.aliyuncs.com/android/{apk}"
    assert data["headers"]["Authorization"].startswith("OSS4-HMAC-SHA256 Credential=test-id/")
    assert data["headers"]["x-oss-content-sha256"] == "UNSIGNED-PAYLOAD"
    assert "test-secret" not in response.text
    acl.assert_awaited_once_with(f"android/{apk}", internal=True)

    for grant in ("private", None):
        acl.return_value = grant
        assert client.get(path, params={"filename": apk}).status_code == 404
    acl.side_effect = OssError(403, "AccessDenied")
    assert client.get(path, params={"filename": apk}).status_code == 503
