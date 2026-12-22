"""IG 相關端點的並行行為與登入錯誤分類

執行：uv run --with pytest pytest tests/
不會連網路：IG 的登入與抓取一律以 monkeypatch 取代。
"""
import asyncio
import os
import sys
import tempfile
import time

# 要在匯入 app 之前設定，auth 模組在匯入時就決定 session 目錄
os.environ.setdefault("SESSION_DIR", tempfile.mkdtemp(prefix="food-map-sessions-"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
import instaloader
import pytest
from fastapi.testclient import TestClient

import api.app as app_module
from config.settings import Config
from src.database.database import DatabaseManager
from src.instagram.extractor import InstagramExtractor
from src.models.models import ExtractResult

USER = "tester"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATABASE_DIR", str(tmp_path))
    app_module.extractor_instances.clear()
    app_module.running_extracts.clear()
    assert DatabaseManager(Config.get_database_path(USER)).init_database()
    yield monkeypatch
    app_module.extractor_instances.clear()


def gather(*calls):
    """並行送出多個請求，回傳 [(response, 花費秒數)]"""
    async def run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            async def one(method, path, delay=0.0, **kw):
                await asyncio.sleep(delay)
                start = time.monotonic()
                response = await client.request(method, path, **kw)
                return response, time.monotonic() - start
            return await asyncio.gather(*(one(*args, **kw) for args, kw in calls))
    return asyncio.run(run())


def logged_in():
    app_module.get_extractor(USER).auth_manager._is_logged_in = True


def test_other_requests_are_not_blocked_while_extracting(env):
    logged_in()

    def slow(self):
        time.sleep(0.8)
        return ExtractResult(success=True, username=USER)

    env.setattr(InstagramExtractor, "extract_saved_posts", slow)
    (extract, took), (parsed, parsed_took) = gather(
        (("POST", f"/extract-sync/{USER}"), {}),
        (("GET", f"/posts/parsed/{USER}"), {"delay": 0.1}),
    )
    assert extract.status_code == parsed.status_code == 200
    assert took >= 0.8
    assert parsed_took < 0.4


def test_concurrent_extracts_hit_instagram_once(env):
    logged_in()
    calls = []

    def slow(self):
        calls.append(1)
        time.sleep(0.4)
        return ExtractResult(success=True, username=USER, new_posts=3)

    env.setattr(InstagramExtractor, "extract_saved_posts", slow)
    results = gather(
        (("POST", f"/extract-sync/{USER}"), {}),
        (("POST", f"/extract-sync/{USER}"), {"delay": 0.1}),
    )
    assert [r.json()["new_posts"] for r, _ in results] == [3, 3]
    assert len(calls) == 1

    # 上一次結束後要能再抓，不能一直回舊結果
    gather((("POST", f"/extract-sync/{USER}"), {}))
    assert len(calls) == 2


def test_failed_extract_reaches_every_waiter_and_can_retry(env):
    logged_in()

    def boom(self):
        time.sleep(0.3)
        raise RuntimeError("boom")

    env.setattr(InstagramExtractor, "extract_saved_posts", boom)
    results = gather(
        (("POST", f"/extract-sync/{USER}"), {}),
        (("POST", f"/extract-sync/{USER}"), {"delay": 0.1}),
    )
    assert [r.status_code for r, _ in results] == [500, 500]
    assert app_module.running_extracts == {}


def test_concurrent_logins_hit_instagram_once(env):
    calls = []

    def slow_login(self, user, password):
        calls.append(user)
        time.sleep(0.3)

    env.setattr(instaloader.Instaloader, "login", slow_login)
    env.setattr(instaloader.Instaloader, "save_session_to_file", lambda self, f: None)
    body = {"username": USER, "password": "pw"}
    results = gather(
        (("POST", "/login"), {"json": body}),
        (("POST", "/login"), {"json": body, "delay": 0.1}),
    )
    assert [r.status_code for r, _ in results] == [200, 200]
    assert len(calls) == 1


@pytest.mark.parametrize("exc,status", [
    (instaloader.exceptions.BadCredentialsException("wrong"), 401),
    (instaloader.exceptions.ConnectionException("timeout"), 503),
    (instaloader.exceptions.InstaloaderException("checkpoint required"), 503),
])
def test_login_status_tells_wrong_password_from_unavailable(env, exc, status):
    def fail(self, user, password):
        raise exc

    env.setattr(instaloader.Instaloader, "login", fail)
    r = TestClient(app_module.app).post("/login", json={"username": USER, "password": "pw"})
    assert r.status_code == status


def test_login_still_reports_2fa(env):
    def need_2fa(self, user, password):
        raise instaloader.exceptions.TwoFactorAuthRequiredException("2fa")

    env.setattr(instaloader.Instaloader, "login", need_2fa)
    r = TestClient(app_module.app).post("/login", json={"username": USER, "password": "pw"})
    assert r.status_code == 200
    assert r.json()["needs_2fa"] is True
