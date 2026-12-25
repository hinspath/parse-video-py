import json

import httpx
import pytest
from fastapi.testclient import TestClient

from parse_video_py import parse_stats, parse_video_share_url, web
from parse_video_py.parser.wechat_channels import WeChatChannels, YuanbaoSessionError

SHARE = "https://weixin.qq.com/sph/TestShortId"
VIDEO = "https://finder.video.qq.com/preview?x=1&y=2"
COOKIE = "hy_user=test-user; hy_token=example-only=="
AUTH = ("test-admin", "test-password")
COOKIE_API = "/api/platform_cookies"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(WeChatChannels, "cookie", "")
    monkeypatch.setattr(web, "PLATFORM_COOKIE_FILE", tmp_path / "platform.json")
    monkeypatch.setattr(web, "DOUYIN_COOKIE_FILE", tmp_path / "douyin.txt")
    monkeypatch.setattr(web, "PARSE_STATS_FILE", tmp_path / "stats.db")
    monkeypatch.setattr(web, "ADMIN_USERNAME", AUTH[0])
    monkeypatch.setattr(web, "ADMIN_PASSWORD", AUTH[1])
    monkeypatch.setattr(web, "MINIPROGRAM_AUTH_MODE", "api_key")
    monkeypatch.setattr(web, "MINIPROGRAM_API_KEY", "demo-mini")
    monkeypatch.setattr(web, "TURNSTILE_SECRET_KEY", "")
    monkeypatch.setattr(web, "_read_download_proxy_enabled", lambda: True)
    return TestClient(web.app)


def save(client, value, auth=AUTH):
    return client.post(
        COOKIE_API, auth=auth, json={"password": "", "cookies": {"yuanbao": value}}
    )


def mock_http(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )


def test_admin_update_is_private_and_does_not_change_douyin(client, monkeypatch):
    web.PLATFORM_COOKIE_FILE.write_text('{"douyin":"old","redbook":"kept"}')
    web.DOUYIN_COOKIE_FILE.write_text("updated-elsewhere")
    monkeypatch.setattr(
        web.DouYin, "update_cookie", lambda *_: pytest.fail("unrelated write")
    )
    assert "globalCookieYuanbao" in client.get("/admin", auth=AUTH).text
    assert "globalCookieYuanbao" not in client.get("/").text
    assert save(client, COOKIE, auth=None).status_code == 403
    monkeypatch.setattr(web, "DOUYIN_COOKIE_UPDATE_PASSWORD", "legacy-only")
    denied = client.post(
        COOKIE_API,
        json={
            "password": "legacy-only",
            "cookies": {"yuanbao": COOKIE},
        },
    )
    assert denied.status_code == 403
    assert client.get(COOKIE_API + "/status").status_code == 401
    result = save(client, "Cookie: analytics=discard; " + COOKIE + "; other=discard")
    assert result.json()["data"]["yuanbao"] is True
    assert "example-only" not in result.text
    persisted = json.loads(web.PLATFORM_COOKIE_FILE.read_text())
    assert persisted["yuanbao"] == COOKIE
    assert persisted["redbook"] == "kept" and persisted["douyin"] == "old"
    assert web.DOUYIN_COOKIE_FILE.read_text() == "updated-elsewhere"
    assert WeChatChannels.cookie == COOKIE
    assert save(client, "hy_token=incomplete").status_code == 400
    assert save(client, COOKIE + "\nOther: value").status_code == 400
    assert WeChatChannels.cookie == COOKIE
    status = client.get(COOKIE_API + "/status", auth=AUTH)
    assert (
        status.json()["data"]["yuanbao"] is True and "example-only" not in status.text
    )
    assert save(client, "").json()["data"]["yuanbao"] is False
    assert WeChatChannels.cookie == ""


@pytest.mark.parametrize("endpoint", ["/api/parse", "/video/share/url/parse"])
def test_share_to_signed_download(client, monkeypatch, endpoint):
    save(client, COOKIE)
    WeChatChannels.cookie = ""
    web._bootstrap_persisted_cookies()
    requests = []

    def handle(req):
        requests.append(req)
        body = json.loads(req.content)
        if req.url.host == "yuanbao.tencent.com":
            assert req.headers["cookie"] == COOKIE
            assert body == {"type": "video_channel_url", "url": SHARE, "scene": 1}
            return httpx.Response(
                200,
                json={
                    "data": {
                        "playable_url": "https://channels.weixin.qq.com/preview?token=abc%2B1&eid=e",
                    }
                },
            )
        assert req.url.host == "channels.weixin.qq.com"
        assert "cookie" not in req.headers
        assert body == {"baseReq": {"generalToken": "abc+1"}, "exportId": "e"}
        return httpx.Response(
            201,
            json={
                "errCode": 0,
                "data": {
                    "authorInfo": {"nickname": "Author"},
                    "feedInfo": {
                        "description": "test video",
                        "coverUrl": "https://mmbiz.qpic.cn/image",
                        "h265VideoInfo": {"url": VIDEO + "&codec=hevc"},
                        "h264VideoInfo": {
                            "videoUrl": VIDEO,
                            "width": 720,
                            "height": 1280,
                        },
                        "videoUrl": VIDEO,
                    },
                },
            },
        )

    mock_http(monkeypatch, handle)
    result = client.get(
        endpoint,
        params={"url": "文案 " + SHARE},
        headers={
            "x-api-key": "demo-mini",
            "x-yuanbao-cookie": "must-not-override",
        },
    )
    assert result.json()["code"] == 200 and len(requests) == 2
    data = result.json()["data"]
    assert data["url"] == data["video_url"] == VIDEO
    assert data["author"]["name"] == "Author" and data["title"] == "test video"
    assert data["cover"] == "https://mmbiz.qpic.cn/image"
    assert [v["codec"] for v in data["qualities"]] == ["h264", "h265"]
    assert data["qualities"][0]["label"] == "720P · H.264"
    assert data["download_url"] == data["qualities"][0]["download_url"]
    assert "example-only" not in result.text and "abc+1" not in result.text
    assert b"example-only" not in web.PARSE_STATS_FILE.read_bytes()


@pytest.mark.asyncio
async def test_validation_precedes_network(monkeypatch):
    monkeypatch.setattr(WeChatChannels, "cookie", "")
    mock_http(monkeypatch, lambda req: pytest.fail("unexpected request"))
    for bad in [
        "https://evilweixin.qq.com/sph/foo",
        "https://mp.weixin.qq.com/s/article",
    ]:
        with pytest.raises(ValueError, match="/sph/"):
            await parse_video_share_url(bad)
    link = SHARE.replace("weixin.", "mp.weixin.")
    assert parse_stats.platform_for_url(link) == "wechat_channels"
    with pytest.raises(YuanbaoSessionError, match="暂未配置") as error:
        await parse_video_share_url(link)
    assert parse_stats.failure_reason(error.value) == "yuanbao_session"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [401, 403, 302, 429, 500, 200])
async def test_failures_never_forward_credentials_or_expose_response(monkeypatch, code):
    monkeypatch.setattr(WeChatChannels, "cookie", COOKIE)
    seen = []

    def handle(req):
        seen.append(req.url.host)
        return httpx.Response(
            code,
            headers={"Location": "https://other.invalid/"},
            json={"data": {"title": COOKIE}},
        )

    mock_http(monkeypatch, handle)
    with pytest.raises(ValueError) as error:
        await parse_video_share_url(SHARE)
    assert seen == ["yuanbao.tencent.com"]
    assert COOKIE not in str(error.value)
    assert isinstance(error.value, YuanbaoSessionError) == (code in (401, 403))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage, error",
    [("yuanbao", httpx.ConnectTimeout), ("channels_feed", httpx.ReadTimeout)],
)
async def test_upstream_timeout_is_scoped_and_redacted(
    monkeypatch, caplog, stage, error
):
    monkeypatch.setattr(WeChatChannels, "cookie", COOKIE)

    def handle(req):
        assert req.extensions["timeout"]["connect"] == 15
        assert req.extensions["timeout"]["read"] == 15
        if stage == "channels_feed" and req.url.host == "yuanbao.tencent.com":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "playable_url": "https://channels.weixin.qq.com/?token=private-preview&eid=e"
                    }
                },
            )
        raise error(COOKIE, request=req)

    mock_http(monkeypatch, handle)
    with pytest.raises(httpx.TimeoutException, match="视频号请求超时") as exc:
        await parse_video_share_url(SHARE)
    assert parse_stats.failure_reason(exc.value) == "upstream_timeout"
    assert f"stage={stage} type={error.__name__} elapsed_ms=" in caplog.text
    for private in (COOKIE, SHARE, "private-preview"):
        assert private not in caplog.text and private not in str(exc.value)


def test_no_false_success_and_only_valid_fallback_sources():
    feed = {"coverUrl": "https://mmbiz.qpic.cn/cover", "videoUrl": "https://127.0.0.1/"}
    with pytest.raises(ValueError, match="视频地址"):
        WeChatChannels._video_info({"feedInfo": feed}, None)
    feed["h265VideoInfo"] = {"videoUrl": VIDEO}
    info = WeChatChannels._video_info({"feedInfo": feed}, "title")
    assert info.video_url == VIDEO and info.video_urls[0].codec == "h265"
    assert info.video_urls[0].label == "H.265"
