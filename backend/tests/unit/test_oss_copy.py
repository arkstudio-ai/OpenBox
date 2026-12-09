"""OSS server-side copy signing: canonical x-oss-* headers enter the signature."""
from core.oss import OssClient


def _client():
    return OssClient("bucket", "cn-shanghai", "oss-cn-shanghai.aliyuncs.com", "ak", "sk")


def test_copy_presign_includes_canonical_header_line(monkeypatch):
    client = _client()
    captured = {}

    def spy_sign(string_to_sign):
        captured["sts"] = string_to_sign
        return "sig"

    monkeypatch.setattr(client, "_sign", spy_sign)
    url = client._presign(
        "PUT", "dest/key.mp4", 120,
        canonical_headers={"x-oss-copy-source": "/bucket/src/key.mp4"},
    )
    lines = captured["sts"].split("\n")
    # VERB, Content-MD5(empty), Content-Type(empty), Expires, header line, resource
    assert lines[0] == "PUT"
    assert lines[4] == "x-oss-copy-source:/bucket/src/key.mp4"
    assert lines[5] == "/bucket/dest/key.mp4"
    assert "Signature=sig" in url


async def test_copy_that_must_not_overwrite_signs_and_sends_the_header(monkeypatch):
    import httpx

    client = _client()
    signed, sent = [], []
    monkeypatch.setattr(client, "_sign", lambda sts: signed.append(sts) or "sig")

    def oss(request):
        sent.append(request)
        return httpx.Response(409, content=b"<Error><Code>FileAlreadyExists</Code></Error>")

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(oss), **kw))
    assert await client.copy("assets/u/a/upload/f.txt", "assets/u/a/f.txt", forbid_overwrite=True) is None
    [put] = sent
    assert put.method == "PUT" and put.headers["x-oss-forbid-overwrite"] == "true"
    assert signed[0].endswith("x-oss-copy-source:/bucket/assets/u/a/upload/f.txt\n"
                              "x-oss-forbid-overwrite:true\n/bucket/assets/u/a/f.txt")


def test_presign_without_headers_is_unchanged(monkeypatch):
    client = _client()
    captured = {}
    monkeypatch.setattr(client, "_sign", lambda sts: captured.setdefault("sts", sts) and "s" or "s")
    client._presign("GET", "a/b.png", 60)
    assert captured["sts"] == f"GET\n\n\n{captured['sts'].split(chr(10))[3]}\n/bucket/a/b.png"
