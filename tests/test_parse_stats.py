import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from parse_video_py import parse_stats, web
from parse_video_py.parser.base import ImgInfo, VideoInfo
from parse_video_py.parser.douyin import DouYinWorkUnavailable


STATS_URL = "/api/admin/parse_stats"
MINI_URL = "/api/parse"
WEB_URL = "/video/share/url/parse"
MINI_HEADERS = {"x-api-key": "test-mini-key"}
ADMIN_AUTH = ("stats-admin", "test-admin-password")


def set_stats_date(monkeypatch, year, month, day):
    now = datetime(year, month, day, 12, tzinfo=parse_stats.BEIJING_TIME)
    monkeypatch.setattr(parse_stats, "_now", lambda: now)


@pytest.fixture
def stats_app(monkeypatch, tmp_path):
    path = tmp_path / "runtime" / "parse_stats.sqlite3"
    monkeypatch.setattr(web, "PARSE_STATS_FILE", path)
    monkeypatch.setattr(web, "ADMIN_USERNAME", "stats-admin")
    monkeypatch.setattr(web, "ADMIN_PASSWORD", "test-admin-password")
    monkeypatch.setattr(web, "MINIPROGRAM_AUTH_MODE", "api_key")
    monkeypatch.setattr(web, "MINIPROGRAM_API_KEY", MINI_HEADERS["x-api-key"])
    monkeypatch.setattr(web, "TURNSTILE_SECRET_KEY", "")
    set_stats_date(monkeypatch, 2026, 11, 22)
    return TestClient(web.app), path


def get_stats(client, **filters):
    return client.get(
        STATS_URL,
        params=filters,
        auth=ADMIN_AUTH,
    )


def test_stats_requires_admin_basic_auth(stats_app):
    client, path = stats_app
    for headers in ({}, MINI_HEADERS, {"x-auth-token": web.API_SECRET_TOKEN}):
        denied = client.get(STATS_URL, headers=headers)
        assert denied.status_code == 401
        assert denied.headers["www-authenticate"].startswith("Basic")
        assert "no-store" in denied.headers["cache-control"]
        assert client.delete(STATS_URL, headers=headers).status_code == 401
    assert client.get("/admin", auth=("stats-admin", "test-admin-password")).status_code == 200
    assert client.get("/").status_code == 200

    empty = get_stats(client)
    assert empty.status_code == 200
    assert empty.headers["cache-control"] == "private, no-store"
    assert empty.json()["data"]["overall"] == {
        "total": 0, "success": 0, "failed": 0, "rate": None,
    }
    assert get_stats(client, days=999).status_code == 422
    assert get_stats(client, channel="other").status_code == 422
    assert get_stats(client, page=0).status_code == 422
    assert get_stats(client, result="other").status_code == 422
    assert not path.exists()


def test_parse_stats_tracks_actual_results_and_share_links(stats_app, monkeypatch):
    client, path = stats_app

    async def parse(url):
        if "private-share-value" in url:
            raise httpx.ReadTimeout("private-observation")
        if "empty" in url:
            return VideoInfo(video_url="", cover_url="")
        return VideoInfo(
            video_url="", cover_url="",
            images=[ImgInfo(live_photo_url="https://media.example/live.mp4")],
        )

    monkeypatch.setattr(web, "parse_video_share_url", parse)
    success = client.get(
        MINI_URL, params={"url": "share-text https://v.douyin.com/ok"}, headers=MINI_HEADERS
    )
    failure = client.get(
        "/api/analysis",
        params={"url": "https://v.douyin.com/private-share-value"},
        headers={**MINI_HEADERS, "x-douyin-cookie": "cookie-private-value"},
    )
    empty = client.get(WEB_URL, params={"url": "https://xhslink.cn/o/empty"})
    invalid = client.get(WEB_URL, params={"url": "invalid"})
    unauthorized = client.get(MINI_URL, params={"url": "https://v.douyin.com/ok"})
    assert [response.status_code for response in (success, failure, empty, invalid)] == [200] * 4
    assert [response.json()["code"] for response in (success, failure, empty, invalid)] == [200, 500, 200, 400]
    assert unauthorized.status_code == 403

    all_stats = get_stats(client, days=2).json()["data"]
    assert all_stats["start"] == "2026-11-21"
    assert all_stats["end"] == "2026-11-22"
    assert all_stats["overall"] == {"total": 4, "success": 1, "failed": 3, "rate": 25.0}
    assert all_stats["platforms"][0] == {
        "platform": "douyin", "total": 2, "success": 1, "failed": 1, "rate": 50.0,
    }
    assert {row["reason"] for row in all_stats["failures"]} == {
        "upstream_timeout", "no_media", "invalid_link",
    }
    assert get_stats(client, channel="miniprogram").json()["data"]["overall"]["rate"] == 50
    assert get_stats(client, channel="web").json()["data"]["overall"]["rate"] == 0
    details = all_stats["details"]["items"]
    assert [item["outcome"] for item in details] == [
        "invalid_link", "no_media", "upstream_timeout", "success",
    ]
    assert details[0]["url"] is None
    assert details[2]["url"] == "https://v.douyin.com/private-share-value"
    assert details[2]["channel"] == "miniprogram"
    assert details[2]["platform"] == "douyin"
    assert details[3]["url"] == "https://v.douyin.com/ok"
    assert details[3]["occurred_at"].endswith("+08:00")
    assert details[3]["duration_ms"] >= 0
    for secret in (b"share-text", b"private-observation", b"cookie-private-value", b"test-mini-key"):
        assert secret not in path.read_bytes()


def test_stats_storage_error_does_not_break_parse(stats_app, monkeypatch):
    client, path = stats_app
    path.mkdir(parents=True)

    async def parse(_url):
        return VideoInfo(video_url="https://media.example/video.mp4", cover_url="")

    monkeypatch.setattr(web, "parse_video_share_url", parse)
    response = client.get(WEB_URL, params={"url": "https://v.douyin.com/ok"})
    assert response.json()["code"] == 200

    failed = get_stats(client)
    assert failed.status_code == 503
    assert failed.json() == {"code": 503, "msg": "解析统计暂不可用"}


def test_persistence_retention_and_windows(tmp_path, monkeypatch):
    path = tmp_path / "parse_stats.sqlite3"
    set_stats_date(monkeypatch, 2026, 10, 21)
    parse_stats.record_outcome(path, "web", "bilibili", "parser_error")
    set_stats_date(monkeypatch, 2026, 11, 20)
    parse_stats.record_outcome(path, "miniprogram", "kuaishou", "success")
    set_stats_date(monkeypatch, 2026, 11, 22)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(
            lambda _: parse_stats.record_outcome(path, "web", "douyin", "success"),
            range(12),
        ))
    assert parse_stats.read_summary(path, 2, "all")["overall"]["total"] == 12
    month = parse_stats.read_summary(path, 30, "all")
    assert month["overall"]["total"] == 13
    assert month["details"]["total"] == 13
    assert month["failures"] == []


def test_stats_pages_keep_order_and_filter_details(stats_app):
    client, path = stats_app
    for index in range(parse_stats.DETAIL_PAGE_SIZE + 2):
        parse_stats.record_outcome(
            path, "web", "douyin", "success", f"https://v.douyin.com/{index}"
        )
    parse_stats.record_outcome(path, "miniprogram", "redbook", "upstream_timeout")
    first = get_stats(client, channel="web").json()["data"]["details"]
    assert first["page"] == 1
    assert first["pages"] == 2
    assert len(first["items"]) == parse_stats.DETAIL_PAGE_SIZE
    parse_stats.record_outcome(path, "web", "douyin", "success")
    second = get_stats(client, channel="web", page=2, through=first["through"]).json()["data"]["details"]
    assert second["page"] == 2
    assert [row["url"] for row in second["items"]] == [
        "https://v.douyin.com/1", "https://v.douyin.com/0",
    ]
    failures = get_stats(client, result="failed").json()["data"]
    assert failures["overall"]["failed"] == 1
    assert failures["details"]["total"] == 1
    assert failures["details"]["items"][0]["platform"] == "redbook"


def test_clear_stats_removes_migrated_totals_and_new_details(stats_app):
    client, path = stats_app
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(parse_stats._SCHEMA)
        db.execute("INSERT INTO parse_daily VALUES ('2026-11-20', 'web', 'douyin', 'success', 5)")
    migrated = get_stats(client).json()["data"]
    assert migrated["overall"]["total"] == 5
    assert migrated["details"]["total"] == 0

    parse_stats.record_outcome(path, "miniprogram", "redbook", "upstream_timeout")
    assert client.delete(STATS_URL, auth=("stats-admin", "wrong")).status_code == 401
    assert get_stats(client).json()["data"]["overall"]["total"] == 6
    cleared = client.delete(STATS_URL, auth=ADMIN_AUTH)
    assert cleared.status_code == 200
    assert cleared.headers["cache-control"] == "private, no-store"
    empty = get_stats(client, days=30).json()["data"]
    assert empty["overall"]["total"] == 0
    assert empty["details"]["total"] == 0
    parse_stats.record_outcome(path, "web", "douyin", "success")
    assert get_stats(client).json()["data"]["overall"]["total"] == 1


def test_platform_classification_is_hostname_only():
    assert parse_stats.platform_for_url("https://WWW.DOUYIN.COM/video/123") == "douyin"
    assert parse_stats.platform_for_url("https://xhslink.cn/o/test") == "redbook"
    assert parse_stats.platform_for_url("https://bad.example/?q=xhslink.cn") == "unknown"
    assert parse_stats.platform_for_url("https://xhslink.cn.bad.example/") == "unknown"


def test_douyin_missing_work_has_distinct_failure_reason():
    assert parse_stats.failure_reason(DouYinWorkUnavailable()) == "upstream_no_work"
