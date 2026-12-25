"""微信视频号公开分享链接。元宝登录态只用于换取本条作品的预览信息。"""

import logging
import re
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .base import BaseParser, VideoAuthor, VideoInfo, VideoQuality

logger = logging.getLogger(__name__)


class YuanbaoSessionError(ValueError):
    """可在后台通过更新元宝 Cookie 解决的错误。"""


def normalize_yuanbao_cookie(value: str) -> str:
    """只保存元宝需要的两个字段，避免带入浏览器中的其它腾讯产品凭据。"""
    value = value.strip()
    if not value:
        return ""
    if "\r" in value or "\n" in value:
        raise ValueError("元宝 Cookie 应为单行请求头")
    fields = {}
    for pair in re.sub(r"^cookie:\s*", "", value, flags=re.I).split(";"):
        key, _, part = pair.strip().partition("=")
        if key in ("hy_user", "hy_token"):
            fields[key] = part.strip()
    if not all(
        re.fullmatch(r"[!-~]{1,4096}", fields.get(name, ""))
        for name in ("hy_user", "hy_token")
    ):
        raise ValueError("元宝 Cookie 需要有效的 hy_user 和 hy_token")
    return f"hy_user={fields['hy_user']}; hy_token={fields['hy_token']}"


def _media_url(value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        url = urlsplit(value)
        if (
            url.scheme in ("https", "http")
            and url.netloc.lower().endswith(
                (
                    ".video.qq.com",
                    ".tc.qq.com",
                    ".weixin.qq.com",
                    ".qpic.cn",
                    ".qlogo.cn",
                )
            )
            and url.username is None
            and "\\" not in value
        ):
            return url._replace(scheme="https").geturl()
    except ValueError:
        pass
    return ""


def _number(value: object) -> int:
    return int(value) if isinstance(value, int) and value > 0 else 0


class WeChatChannels(BaseParser):
    _PARSE = "https://yuanbao.tencent.com/api/weixin/get_parse_result"
    _PREVIEW = "https://channels.weixin.qq.com/finder-preview/pages/feed"
    _FEED = "https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info"
    cookie = ""

    @staticmethod
    def _response(response: httpx.Response, *, yuanbao: bool = False) -> dict:
        if yuanbao and response.status_code in (401, 403):
            raise YuanbaoSessionError(
                "腾讯元宝登录已失效或访问受限，请管理员更新 Cookie"
            )
        if response.status_code == 429:
            raise ValueError("视频号请求过于频繁，请稍后重试")
        if not response.is_success:
            raise ValueError("视频号服务暂时不可用，请稍后重试")
        try:
            result = response.json()
        except ValueError:
            raise ValueError("视频号未返回有效数据，请稍后重试") from None
        if not isinstance(result, dict):
            raise ValueError("视频号返回数据格式异常")
        if yuanbao and result.get("code") in (401, 403, "401", "403"):
            raise YuanbaoSessionError(
                "腾讯元宝登录已失效或访问受限，请管理员更新 Cookie"
            )
        if result.get("errCode") not in (None, 0, "0") or not isinstance(
            result.get("data"), dict
        ):
            raise ValueError("未获取到视频号作品，请检查分享链接和作品可见范围")
        return result["data"]

    async def parse_share_url(self, share_url: str) -> VideoInfo:
        link = urlsplit(share_url)
        if (
            link.scheme not in ("http", "https")
            or link.netloc.lower() not in ("weixin.qq.com", "mp.weixin.qq.com")
            or not re.fullmatch(r"/sph/[A-Za-z0-9_-]{1,128}/?", link.path)
        ):
            raise ValueError("请使用微信视频号的 /sph/ 分享链接")
        cookie = normalize_yuanbao_cookie(self.cookie)
        if not cookie:
            raise YuanbaoSessionError("视频号暂未配置腾讯元宝 Cookie，请联系管理员")

        # 禁止自动跟随跳转；Cookie 不放到客户端默认头，更不能传给视频号或 CDN。
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0),
            follow_redirects=False,
            trust_env=False,
            headers={
                "Accept": "application/json, text/plain, */*",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
                ),
            },
        ) as client:
            stage = "yuanbao"
            started = time.monotonic()
            try:
                response = await client.post(
                    self._PARSE,
                    headers={
                        "Origin": "https://yuanbao.tencent.com",
                        "Referer": "https://yuanbao.tencent.com/",
                        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                        "Sec-Fetch-Dest": "empty",
                        "Sec-Fetch-Mode": "cors",
                        "Sec-Fetch-Site": "same-origin",
                        "X-Source": "web",
                        "X-Requested-With": "XMLHttpRequest",
                        "Cookie": cookie,
                    },
                    json={"type": "video_channel_url", "url": share_url, "scene": 1},
                )
                parsed = self._response(response, yuanbao=True)
                query = parse_qs(urlsplit(str(parsed.get("playable_url") or "")).query)
                token = query.get("token", [""])[0]
                eid = query.get("eid", [""])[0] or parsed.get("wx_export_id")
                if not token or not isinstance(eid, str) or not eid:
                    raise ValueError("未获取到视频号预览信息，请重新分享公开作品")

                client.cookies.clear()
                # playable_url 是预览页，不是视频。只取预览参数，请求固定的官方详情接口。
                ref = urlencode(
                    {
                        "entry_card_type": 48,
                        "comment_scene": 39,
                        "appid": 0,
                        "token": token,
                        "entry_scene": 0,
                        "eid": eid,
                    }
                )
                stage = "channels_feed"
                started = time.monotonic()
                response = await client.post(
                    self._FEED,
                    params={
                        "_rid": f"{int(time.time()):x}-{secrets.token_hex(4)}",
                        "_pageUrl": self._PREVIEW,
                    },
                    headers={
                        "Origin": "https://channels.weixin.qq.com",
                        "Referer": f"{self._PREVIEW}?{ref}",
                    },
                    json={"baseReq": {"generalToken": token}, "exportId": eid},
                )
            except httpx.TimeoutException as exc:
                # 不打印请求、异常正文或预览参数，其中可能含有会话信息。
                logger.warning(
                    "WeChat Channels timeout stage=%s type=%s elapsed_ms=%.0f",
                    stage,
                    type(exc).__name__,
                    (time.monotonic() - started) * 1000,
                )
                raise httpx.TimeoutException("视频号请求超时，请稍后重试") from None
            except httpx.HTTPError:
                raise httpx.RequestError("视频号连接失败，请稍后重试") from None
        return self._video_info(self._response(response), parsed.get("title"))

    @staticmethod
    def _video_info(data: dict, title: str | None) -> VideoInfo:
        feed = data.get("feedInfo")
        if not isinstance(feed, dict):
            raise ValueError("未获取到视频号作品详情")
        author = data.get("authorInfo")
        if not isinstance(author, dict):
            author = {}
        qualities = []
        seen = set()
        # 小程序默认 H.264；H.265 只作为候选，不把两种编码误报成两档分辨率。
        for key, codec in (
            ("h264VideoInfo", "h264"),
            ("h265VideoInfo", "h265"),
            ("videoInfo", ""),
            ("videoUrl", ""),
        ):
            item = feed.get(key)
            if key == "videoUrl":
                item = {"videoUrl": item}
            if not isinstance(item, dict):
                continue
            url = _media_url(item.get("videoUrl") or item.get("url"))
            if not url or url in seen:
                continue
            seen.add(url)
            width = _number(item.get("width") or feed.get("width"))
            height = _number(item.get("height") or feed.get("height"))
            label = {"h264": "H.264", "h265": "H.265"}.get(codec, "默认")
            if width and height:
                label = f"{min(width, height)}P · {label}"
            qualities.append(
                VideoQuality(
                    url=url,
                    label=label,
                    codec=codec,
                    width=width,
                    height=height,
                    size=_number(item.get("fileSize")),
                )
            )
        # 只有封面时不能返回成功，否则小程序会误认图片作品，统计也会虚高。
        if not qualities:
            raise ValueError("视频号未返回可播放的视频地址，请确认作品为公开视频")
        return VideoInfo(
            video_url=qualities[0].url,
            video_urls=qualities,
            size=qualities[0].size,
            cover_url=_media_url(feed.get("coverUrl") or feed.get("cover_url")),
            title=feed.get("title")
            or feed.get("description")
            or feed.get("desc")
            or title
            or "",
            author=VideoAuthor(
                uid=author.get("username") or "",
                name=author.get("nickname") or author.get("username") or "",
                avatar=_media_url(author.get("headImgUrl") or author.get("avatarUrl")),
            ),
        )

    async def parse_video_id(self, video_id: str) -> VideoInfo:
        raise NotImplementedError("微信视频号请使用分享链接解析")
