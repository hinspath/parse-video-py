import asyncio
import json

import httpx
import pytest

from parse_video_py.parser.redbook import RedBook

SHARE_URL = "https://xhslink.cn/o/4gG8wLbg1UP"
NOTE_URL = "https://www.xiaohongshu.com/discovery/item/note-id?xsec_token=share-token"
VIDEO_URL = "https://sns-video.example.com/video.mp4"


def _note_html(*, images=False, streams=None):
    data = {
        "type": "normal" if images else "video",
        "title": "Test note",
        "user": {"userId": "author-id", "nickname": "Author", "avatar": ""},
        "imageList": [
            {
                "urlDefault": "https://sns-img.example.com/notes_pre_post/image-id!webp",
                "livePhoto": True,
                "stream": {"h264": [{"masterUrl": VIDEO_URL}]},
            }
        ],
    }
    if not images:
        data["video"] = {
            "media": {
                "stream": {
                    "h264": (
                        streams if streams is not None else [{"masterUrl": VIDEO_URL}]
                    )
                }
            },
            "capa": {"duration": 862},
        }
    state = {
        "note": {
            "currentNoteId": "note-id",
            "noteDetailMap": {"note-id": {"note": data}},
        }
    }
    return "<script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script>"


def _mock_client(monkeypatch, handler):
    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        "parse_video_py.parser.redbook.httpx.AsyncClient",
        lambda **kwargs: async_client(transport=transport, **kwargs),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("images", [False, True])
async def test_valid_video_and_live_photo_do_not_retry(monkeypatch, images):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=_note_html(images=images))

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert len(requests) == 1
    assert requests[0].headers["User-Agent"] == RedBook._USER_AGENTS[0]
    assert info.title == "Test note"
    if images:
        assert info.video_url == ""
        assert info.images[0].live_photo_url == VIDEO_URL
        assert info.images[0].url == (
            "https://ci.xiaohongshu.com/notes_pre_post/image-id?imageView2/format/jpg"
        )
    else:
        assert info.video_url == VIDEO_URL


@pytest.mark.asyncio
async def test_login_redirect_retries_share_url_with_fallback(monkeypatch):
    share_requests = []
    note_requests = []

    def handler(request):
        if str(request.url) == SHARE_URL:
            share_requests.append(request)
            assert "cookie" not in request.headers
            return httpx.Response(302, headers={"Location": NOTE_URL})
        if request.url.path == "/login":
            return httpx.Response(200, text="<html>Login</html>")
        note_requests.append(request)
        assert request.url.params["xsec_token"] == "share-token"
        if len(share_requests) == 1:
            return httpx.Response(
                302,
                headers={
                    "Location": "https://www.xiaohongshu.com/login",
                    "Set-Cookie": "blocked=1; Domain=.xiaohongshu.com; Path=/",
                },
            )
        assert "cookie" not in request.headers
        return httpx.Response(200, text=_note_html())

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert info.video_url == VIDEO_URL
    assert len(note_requests) == 2
    assert [request.headers["User-Agent"] for request in share_requests] == list(
        RedBook._USER_AGENTS
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_type", [httpx.ConnectTimeout, httpx.ReadTimeout])
async def test_upstream_timeout_retries_from_share_url(monkeypatch, timeout_type):
    attempts = []

    def handler(request):
        if str(request.url) == SHARE_URL:
            attempts.append(request.headers["User-Agent"])
            return httpx.Response(302, headers={"Location": NOTE_URL})
        if len(attempts) == 1:
            raise timeout_type("", request=request)
        return httpx.Response(200, text=_note_html())

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert info.video_url == VIDEO_URL
    assert attempts == list(RedBook._USER_AGENTS)


@pytest.mark.asyncio
async def test_share_redirect_chain_deadline_uses_fallback(monkeypatch):
    attempts = []

    async def handler(request):
        if str(request.url) == SHARE_URL:
            attempts.append(request.headers["User-Agent"])
            return httpx.Response(302, headers={"Location": NOTE_URL})
        if len(attempts) == 1:
            await asyncio.Event().wait()
        return httpx.Response(200, text=_note_html())

    monkeypatch.setattr(RedBook, "_NOTE_ATTEMPT_TIMEOUT", 0.05)
    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert info.video_url == VIDEO_URL
    assert attempts == list(RedBook._USER_AGENTS)


@pytest.mark.asyncio
async def test_both_upstream_attempts_timeout_with_clear_error(monkeypatch):
    attempts = []

    def handler(request):
        attempts.append(request.headers["User-Agent"])
        raise httpx.ReadTimeout("", request=request)

    _mock_client(monkeypatch, handler)
    with pytest.raises(httpx.TimeoutException, match="小红书上游请求超时"):
        await RedBook().parse_share_url(SHARE_URL)

    assert attempts == list(RedBook._USER_AGENTS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        "<html>No initial state</html>",
        '<script>window.__INITIAL_STATE__={"user": {}}</script>',
        '<script>window.__INITIAL_STATE__={"note": {}}</script>',
        '<script>window.__INITIAL_STATE__={"note": {"currentNoteId": "missing", "noteDetailMap": {}}}</script>',
        "<script>window.__INITIAL_STATE__={invalid</script>",
    ],
)
async def test_missing_note_has_friendly_error_and_bounded_retry(monkeypatch, body):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=body)

    _mock_client(monkeypatch, handler)
    with pytest.raises(ValueError, match="小红书"):
        await RedBook().parse_share_url(SHARE_URL)
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_login_on_both_attempts_reports_login_requirement(monkeypatch):
    share_requests = []

    def handler(request):
        if request.url.path == "/login":
            return httpx.Response(200, text="<html>Login</html>")
        share_requests.append(request)
        return httpx.Response(
            302, headers={"Location": "https://www.xiaohongshu.com/login"}
        )

    _mock_client(monkeypatch, handler)
    with pytest.raises(ValueError, match="登录"):
        await RedBook().parse_share_url(SHARE_URL)
    assert len(share_requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429])
async def test_access_restrictions_have_friendly_error(monkeypatch, status):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status)

    _mock_client(monkeypatch, handler)
    with pytest.raises(ValueError, match="限制了访问"):
        await RedBook().parse_share_url(SHARE_URL)
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_expired_share_link_has_friendly_error(monkeypatch):
    _mock_client(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            text='<script>window.__INITIAL_STATE__={"note": {"currentNoteId": "undefined"}}</script>',
        ),
    )
    with pytest.raises(ValueError, match="分享链接已失效"):
        await RedBook().parse_share_url(SHARE_URL)


@pytest.mark.asyncio
async def test_video_exposes_720p_size_and_duration(monkeypatch):
    streams = [
        {
            "masterUrl": VIDEO_URL,
            "width": 1280,
            "height": 720,
            "avgBitrate": 2501225,
            "size": 269528039,
            "duration": 862067,
            "qualityType": "HD",
        }
    ]
    _mock_client(
        monkeypatch,
        lambda request: httpx.Response(200, text=_note_html(streams=streams)),
    )
    info = await RedBook().parse_share_url(SHARE_URL)

    assert info.video_url == VIDEO_URL
    assert info.duration == 862067
    assert info.size == 269528039
    assert len(info.video_urls) == 1
    assert info.video_urls[0].label == "720P"
    assert info.video_urls[0].size == 269528039
    assert info.video_urls[0].bit_rate == 2501225


@pytest.mark.asyncio
async def test_all_h264_qualities_are_sorted_and_retained(monkeypatch):
    smaller = {
        "masterUrl": "https://sns-video.example.com/720.mp4",
        "width": 720,
        "height": 1280,
        "size": 100000000,
    }
    larger = {
        "masterUrl": VIDEO_URL,
        "width": 1920,
        "height": 1080,
        "size": 400000000,
    }
    _mock_client(
        monkeypatch,
        lambda request: httpx.Response(
            200, text=_note_html(streams=[smaller, larger, smaller, {}])
        ),
    )
    info = await RedBook().parse_share_url(SHARE_URL)

    assert [quality.label for quality in info.video_urls] == ["1080P", "720P"]
    assert [quality.size for quality in info.video_urls] == [400000000, 100000000]
    assert info.video_url == VIDEO_URL
    assert info.duration == 862000


def test_quality_metadata_handles_unknown_values():
    qualities = RedBook._video_qualities(
        [
            None,
            {
                "masterUrl": VIDEO_URL,
                "width": "720",
                "height": "1280",
                "size": "invalid",
                "avgBitrate": None,
            },
        ]
    )

    assert len(qualities) == 1
    assert qualities[0].label == "720P"
    assert qualities[0].size == 0


def _mobile_html(streams, note_id="note-id", h265_streams=None):
    state = {
        "noteData": {
            "data": {
                "noteData": {
                    "noteId": note_id,
                    "video": {
                        "media": {
                            "stream": {"h264": streams, "h265": h265_streams or []}
                        }
                    },
                }
            }
        }
    }
    return "<script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script>"


@pytest.mark.asyncio
async def test_large_desktop_video_adds_smaller_mobile_720p_stream(monkeypatch):
    desktop = {
        "masterUrl": VIDEO_URL,
        "width": 1280,
        "height": 720,
        "size": 269528039,
        "avgBitrate": 2501225,
    }
    mobile = {
        "masterUrl": "https://sns-video.example.com/mobile.mp4",
        "width": 1280,
        "height": 720,
        "size": 168731842,
        "avgBitrate": 1565835,
    }
    requests = []

    def handler(request):
        requests.append(request)
        if request.headers["User-Agent"] == RedBook._MOBILE_USER_AGENT:
            return httpx.Response(200, text=_mobile_html([mobile]))
        return httpx.Response(200, text=_note_html(streams=[desktop]))

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert len(requests) == 2
    assert info.video_url == VIDEO_URL
    assert [quality.size for quality in info.video_urls] == [269528039, 168731842]
    assert info.video_urls[1].url == mobile["masterUrl"]
    assert info.video_urls[1].label == "720P · 1566kbps"
    assert info.video_urls[1].size < 200 * 1024 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mobile_response", ["unavailable", "other-note", "malformed", "empty-video"]
)
async def test_mobile_lookup_failure_keeps_valid_desktop_resource(
    monkeypatch, mobile_response
):
    desktop = {"masterUrl": VIDEO_URL, "width": 1280, "height": 720, "size": 269528039}

    def handler(request):
        if request.headers["User-Agent"] != RedBook._MOBILE_USER_AGENT:
            return httpx.Response(200, text=_note_html(streams=[desktop]))
        if mobile_response == "unavailable":
            return httpx.Response(403)
        if mobile_response == "malformed":
            return httpx.Response(
                200, text="<script>window.__INITIAL_STATE__={invalid</script>"
            )
        if mobile_response == "empty-video":
            return httpx.Response(
                200,
                text='<script>window.__INITIAL_STATE__={"noteData":{"data":{"noteData":{"noteId":"note-id","video":null}}}}</script>',
            )
        return httpx.Response(
            200,
            text=_mobile_html(
                [
                    {
                        "masterUrl": "https://sns-video.example.com/wrong-note.mp4",
                        "size": 10000000,
                    }
                ],
                note_id="different-note",
            ),
        )

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert info.video_url == VIDEO_URL
    assert len(info.video_urls) == 1
    assert info.size == 269528039


@pytest.mark.parametrize(
    "marker",
    [
        {"streamType": 259},
        {"streamDesc": "MINI_APP_259"},
        {"masterUrl": "https://sns-video.example.com/stream/79/110/259/video_259.mp4"},
    ],
)
def test_watermarked_mobile_stream_is_excluded(marker):
    stream = {
        "masterUrl": VIDEO_URL,
        "width": 1280,
        "height": 720,
        "size": 168731842,
        **marker,
    }

    assert RedBook._video_qualities([stream]) == []


@pytest.mark.asyncio
async def test_mobile_watermarked_h264_is_replaced_by_clean_h265(monkeypatch):
    desktop = {
        "masterUrl": VIDEO_URL,
        "width": 1280,
        "height": 720,
        "size": 269528039,
        "avgBitrate": 2501225,
        "videoCodec": "h264",
    }
    watermarked = {
        "masterUrl": "https://sns-video.example.com/watermarked.mp4",
        "streamType": 259,
        "streamDesc": "MINI_APP_259",
        "width": 1280,
        "height": 720,
        "size": 168731842,
        "avgBitrate": 1565835,
    }
    clean = {
        "masterUrl": "https://sns-video.example.com/clean-hevc.mp4",
        "streamType": 309,
        "streamDesc": "X265_MP4_WEB_309_h5",
        "videoCodec": "hevc",
        "width": 1280,
        "height": 720,
        "size": 113030402,
        "avgBitrate": 1048924,
    }

    def handler(request):
        if request.headers["User-Agent"] == RedBook._MOBILE_USER_AGENT:
            return httpx.Response(
                200, text=_mobile_html([watermarked], h265_streams=[clean])
            )
        return httpx.Response(200, text=_note_html(streams=[desktop]))

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert info.video_url == VIDEO_URL
    assert [quality.size for quality in info.video_urls] == [269528039, 113030402]
    assert [quality.codec for quality in info.video_urls] == ["h264", "h265"]
    assert info.video_urls[1].label == "720P · H.265"
    assert info.video_urls[1].url == clean["masterUrl"]


def test_default_preview_prefers_h264_over_h265():
    qualities = RedBook._video_qualities(
        [
            {
                "masterUrl": "https://sns-video.example.com/hevc.mp4",
                "width": 1920,
                "height": 1080,
                "videoCodec": "hevc",
            },
            {
                "masterUrl": VIDEO_URL,
                "width": 1280,
                "height": 720,
                "videoCodec": "h264",
            },
        ]
    )

    assert qualities[0].url == VIDEO_URL
    assert qualities[1].codec == "h265"


@pytest.mark.asyncio
async def test_only_watermarked_resource_returns_a_friendly_error(monkeypatch):
    watermarked = {"masterUrl": VIDEO_URL, "streamType": 259, "size": 168731842}

    def handler(request):
        if request.headers["User-Agent"] == RedBook._MOBILE_USER_AGENT:
            return httpx.Response(403)
        return httpx.Response(200, text=_note_html(streams=[watermarked]))

    _mock_client(monkeypatch, handler)
    with pytest.raises(ValueError, match="无平台水印"):
        await RedBook().parse_share_url(SHARE_URL)


@pytest.mark.asyncio
async def test_desktop_javascript_state_falls_back_to_mobile_live_photo(monkeypatch):
    note = {
        "noteId": "note-id",
        "type": "normal",
        "title": "Mobile Live Photo",
        "user": {"userId": "author-id", "nickName": "Mobile author", "avatar": ""},
        "imageList": [
            {
                "url": "https://sns-img.example.com/notes_pre_post/image-id!webp",
                "livePhoto": True,
                "stream": {"h264": [{"masterUrl": VIDEO_URL}]},
            }
        ],
    }
    state = {"noteData": {"data": {"noteData": note}}}
    requests = []

    def handler(request):
        requests.append(request)
        if request.headers["User-Agent"] != RedBook._MOBILE_USER_AGENT:
            return httpx.Response(
                200,
                text='<script>window.__INITIAL_STATE__={"ids":new Set([])}</script>',
            )
        return httpx.Response(
            200,
            text="<script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script>",
        )

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert len(requests) == 2
    assert info.title == "Mobile Live Photo"
    assert info.author.name == "Mobile author"
    assert info.cover_url == note["imageList"][0]["url"]
    assert info.images[0].live_photo_url == VIDEO_URL
    assert info.images[0].url.endswith("image-id?imageView2/format/jpg")


@pytest.mark.asyncio
async def test_mobile_fallback_keeps_clean_quality_without_duplicate_fetch(monkeypatch):
    requests = []
    clean = {
        "masterUrl": "https://sns-video.example.com/clean.mp4",
        "streamType": 309,
        "size": 113030402,
        "width": 1280,
        "height": 720,
    }
    watermarked = {"masterUrl": VIDEO_URL, "streamType": 259, "size": 168731842}

    def handler(request):
        requests.append(request)
        if request.headers["User-Agent"] != RedBook._MOBILE_USER_AGENT:
            return httpx.Response(200, text="<html>No note data</html>")
        return httpx.Response(
            200, text=_mobile_html([watermarked], h265_streams=[clean])
        )

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)

    assert len(requests) == 2
    assert len(info.video_urls) == 1
    assert info.video_url == clean["masterUrl"]
    assert info.video_urls[0].codec == "h265"
    assert info.video_urls[0].size == 113030402


def test_desktop_state_keeps_both_clean_codecs():
    note = {
        "video": {
            "media": {
                "stream": {
                    "h264": [{"masterUrl": VIDEO_URL}],
                    "h265": [
                        {"masterUrl": "https://sns-video.example.com/clean-hevc.mp4"}
                    ],
                }
            }
        }
    }
    qualities = RedBook._video_qualities(RedBook._get_video_streams(note))
    assert [quality.codec for quality in qualities] == ["h264", "h265"]


@pytest.mark.asyncio
async def test_desktop_note_survives_unrelated_set_without_evaluating_js(monkeypatch):
    requests = []
    html = _note_html().replace(
        '"note": {',
        '"translate":{"ids":new Set([]),"label":"new Set([])"},"note": {',
        1,
    )

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text=html)

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)
    assert len(requests) == 1
    assert info.video_url == VIDEO_URL
    assert info.title == "Test note"


@pytest.mark.asyncio
async def test_desktop_undefined_retries_mobile_and_skips_empty_live_entry(monkeypatch):
    def handler(request):
        if request.headers["User-Agent"] != RedBook._MOBILE_USER_AGENT:
            return httpx.Response(
                200,
                text='<script>window.__INITIAL_STATE__={"note":{"currentNoteId":"undefined"}}</script>',
            )
        note = {
            "imageList": [
                {
                    "url": "https://sns-img.example.com/photo.jpg",
                    "livePhoto": True,
                    "stream": {"h264": [{}, None, {"masterUrl": VIDEO_URL}]},
                }
            ]
        }
        state = {"noteData": {"data": {"noteData": note}}}
        return httpx.Response(
            200,
            text="<script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script>",
        )

    _mock_client(monkeypatch, handler)
    info = await RedBook().parse_share_url(SHARE_URL)
    assert info.images[0].live_photo_url == VIDEO_URL


@pytest.mark.asyncio
async def test_no_media_does_not_count_as_success(monkeypatch):
    html = _note_html(images=True).replace("urlDefault", "missing")
    _mock_client(monkeypatch, lambda req: httpx.Response(200, text=html))
    with pytest.raises(ValueError, match="未返回可用"):
        await RedBook().parse_share_url(SHARE_URL)


@pytest.mark.asyncio
async def test_expired_mobile_supplement_does_not_discard_desktop_video(monkeypatch):
    def handler(request):
        if request.headers["User-Agent"] == RedBook._MOBILE_USER_AGENT:
            return httpx.Response(
                200,
                text='<script>window.__INITIAL_STATE__={"note":{"currentNoteId":"undefined"}}</script>',
            )
        return httpx.Response(
            200,
            text=_note_html(
                streams=[{"masterUrl": VIDEO_URL, "size": 250 * 1024 * 1024}]
            ),
        )

    _mock_client(monkeypatch, handler)
    assert (await RedBook().parse_share_url(SHARE_URL)).video_url == VIDEO_URL
