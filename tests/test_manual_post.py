"""POST /posts/manual/{username} 的測試

執行：uv run --with pytest pytest tests/
不會連網路：LLM 分類一律以 monkeypatch 取代。
"""
import os
import sqlite3
import sys
import tempfile

# 要在匯入 app 之前設定，auth 模組在匯入時就決定 session 目錄
os.environ.setdefault("SESSION_DIR", tempfile.mkdtemp(prefix="food-map-sessions-"))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from fastapi.testclient import TestClient

import api.app as app_module
from config.settings import Config
from src.ai.analyzer import PostAnalyzer, CATEGORIES
from src.database.database import DatabaseManager, match_reason, store_name_key

USER = "tester"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "DATABASE_DIR", str(tmp_path))
    monkeypatch.setattr(Config, "OPENROUTER_API_KEY", "test-key")
    app_module.extractor_instances.clear()
    db_path = Config.get_database_path(USER)
    db = DatabaseManager(db_path)
    assert db.init_database()

    calls = []

    async def fake_classify(self, name, address=None):
        calls.append((name, address))
        return "拉麵"

    monkeypatch.setattr(PostAnalyzer, "classify_store", fake_classify)
    client = TestClient(app_module.app)
    yield client, db_path, calls
    app_module.extractor_instances.clear()


def insert_existing(db_path, post_id, store, address, lat, lng, deleted=False):
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO posts (post_id, author, post_date, post_type, url, content,
                              parsed_store, parsed_address, parsed_category, latitude, longitude, deleted_at)
           VALUES (?, 'someone', '2026-01-01T00:00:00', '影片', 'https://x', 'c', ?, ?, '其他', ?, ?, ?)""",
        (post_id, store, address, lat, lng, "2026-02-01 00:00:00" if deleted else None),
    )
    conn.commit()
    conn.close()


BODY = {
    "parsed_store": "一蘭拉麵 台北本店",
    "parsed_address": "台北市信義區松壽路11號",
    "latitude": 25.0360,
    "longitude": 121.5660,
}


def test_creates_post_with_llm_category(env):
    client, db_path, calls = env
    r = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r.status_code == 201, r.text
    data = r.json()
    post = data["post"]
    assert data["category_source"] == "llm"
    assert post["post_id"].startswith("manual-")
    assert post["parsed_store"] == BODY["parsed_store"]
    assert post["parsed_address"] == BODY["parsed_address"]
    assert post["parsed_category"] == "拉麵"
    assert post["latitude"] == BODY["latitude"] and post["longitude"] == BODY["longitude"]
    assert post["created_at"].endswith("Z") and post["visited_at"] is None
    assert calls == [(BODY["parsed_store"], BODY["parsed_address"])]

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT author, post_type, url, content, post_date FROM posts WHERE post_id = ?", (post["post_id"],)
    ).fetchone()
    conn.close()
    author, post_type, url, content, post_date = row
    assert author == "手動新增" and post_type == "manual"
    assert url.startswith("https://maps.apple.com/?ll=25.036,121.566&q=")
    assert BODY["parsed_store"] in content and post_date

    # 會出現在 App 同步用的清單裡，但不會被 analyze 挑去重跑
    parsed = client.get(f"/posts/parsed/{USER}").json()["posts"]
    assert [p["post_id"] for p in parsed] == [post["post_id"]]
    assert client.get(f"/posts/unparsed/{USER}").json()["count"] == 0


def test_given_category_skips_llm(env):
    client, _, calls = env
    r = client.post(f"/posts/manual/{USER}", json={**BODY, "parsed_category": "咖啡・飲品"})
    assert r.status_code == 201
    assert r.json()["post"]["parsed_category"] == "咖啡・飲品"
    assert r.json()["category_source"] == "request"
    assert calls == []


def test_invalid_category_is_422(env):
    client, _, _ = env
    r = client.post(f"/posts/manual/{USER}", json={**BODY, "parsed_category": "拉麵店"})
    assert r.status_code == 422


@pytest.mark.parametrize("patch", [
    {"parsed_store": "   "},
    {"parsed_address": ""},
    {"latitude": 91},
    {"longitude": -181},
])
def test_bad_input_is_422(env, patch):
    client, _, _ = env
    assert client.post(f"/posts/manual/{USER}", json={**BODY, **patch}).status_code == 422


def test_strips_whitespace(env):
    client, _, _ = env
    r = client.post(f"/posts/manual/{USER}", json={**BODY, "parsed_store": "  一蘭  "})
    assert r.status_code == 201
    assert r.json()["post"]["parsed_store"] == "一蘭"


def test_llm_failure_falls_back_to_other(env, monkeypatch):
    client, _, _ = env

    async def failing(self, name, address=None):
        return None

    monkeypatch.setattr(PostAnalyzer, "classify_store", failing)
    r = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r.status_code == 201
    assert r.json()["post"]["parsed_category"] == "其他"
    assert r.json()["category_source"] == "fallback"


def test_no_api_key_falls_back_without_calling_llm(env, monkeypatch):
    client, _, calls = env
    monkeypatch.setattr(Config, "OPENROUTER_API_KEY", "")
    r = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r.status_code == 201
    assert r.json()["category_source"] == "fallback"
    assert r.json()["post"]["parsed_category"] == "其他"
    assert calls == []


def test_same_name_far_away_is_409_then_force_inserts(env):
    client, db_path, calls = env
    # 高雄同名分店，距離很遠，但店名完全相同
    insert_existing(db_path, "IG1", "一蘭拉麵台北本店", "高雄市某處", 22.6, 120.3)
    r = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r.status_code == 409
    dups = r.json()["detail"]["duplicates"]
    assert dups[0]["post_id"] == "IG1" and dups[0]["reason"] == "same_name"
    assert dups[0]["distance_m"] > 100_000
    assert calls == []  # 409 時不浪費 LLM 呼叫

    r = client.post(f"/posts/manual/{USER}", json={**BODY, "force": True})
    assert r.status_code == 201
    assert len(client.get(f"/posts/parsed/{USER}").json()["posts"]) == 2


def test_nearby_different_name_is_409(env):
    client, db_path, _ = env
    # 約 11 公尺外、店名完全不同
    insert_existing(db_path, "IG2", "隔壁咖啡", "台北市信義區松壽路11號", 25.0361, 121.5660)
    r = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r.status_code == 409
    dup = r.json()["detail"]["duplicates"][0]
    assert dup["reason"] == "nearby" and dup["distance_m"] <= 30


def test_similar_name_within_100m_is_409_but_not_at_300m(env):
    client, db_path, _ = env
    # 約 78 公尺，店名相似（包含關係）
    insert_existing(db_path, "IG3", "一蘭拉麵", "台北市信義區", 25.0367, 121.5660)
    assert client.post(f"/posts/manual/{USER}", json=BODY).status_code == 409

    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE posts SET latitude = 25.0387 WHERE post_id = 'IG3'")  # 約 300 公尺
    conn.commit()
    conn.close()
    assert client.post(f"/posts/manual/{USER}", json=BODY).status_code == 201


def test_unrelated_store_far_away_is_not_duplicate(env):
    client, db_path, _ = env
    insert_existing(db_path, "IG4", "鬍鬚張魯肉飯", "台北市大同區", 25.06, 121.51)
    assert client.post(f"/posts/manual/{USER}", json=BODY).status_code == 201


def test_soft_deleted_store_is_not_duplicate(env):
    client, db_path, _ = env
    insert_existing(db_path, "IG5", BODY["parsed_store"], BODY["parsed_address"],
                    BODY["latitude"], BODY["longitude"], deleted=True)
    assert client.post(f"/posts/manual/{USER}", json=BODY).status_code == 201


def test_unknown_user_is_404(env):
    client, _, _ = env
    assert client.post("/posts/manual/nobody", json=BODY).status_code == 404


def test_match_reason_rules():
    assert store_name_key(" 一蘭 (台北) ") == "一蘭台北"
    row = {"parsed_store": "某店", "latitude": None, "longitude": None}
    assert match_reason("某 店", 25.0, 121.0, row) == "same_name"
    assert match_reason("別家", 25.0, 121.0, row) is None  # 沒座標只看店名


def test_category_list_has_17():
    assert len(CATEGORIES) == 17 and CATEGORIES[-1] == "其他"


def test_same_request_twice_is_409_and_post_matches_parsed_format(env):
    client, _, _ = env
    r = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r.status_code == 201
    assert r.json()["post"] == client.get(f"/posts/parsed/{USER}").json()["posts"][0]
    r2 = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r2.status_code == 409
    assert r2.json()["detail"]["duplicates"][0]["post_id"] == r.json()["post"]["post_id"]


def test_nameless_row_with_coords_nearby_is_409(env):
    client, db_path, _ = env
    insert_existing(db_path, "IG6", "", "台北市信義區松壽路11號", 25.0360, 121.5661)
    r = client.post(f"/posts/manual/{USER}", json=BODY)
    assert r.status_code == 409
    assert r.json()["detail"]["duplicates"][0]["reason"] == "nearby"


def test_concurrent_retry_while_llm_is_slow_inserts_once(env, monkeypatch):
    """App 逾時重送：第一個請求還在等 LLM 時第二個進來，只能寫入一筆"""
    import asyncio
    import httpx

    _, db_path, _ = env

    async def slow(self, name, address=None):
        await asyncio.sleep(0.3)
        return "拉麵"

    monkeypatch.setattr(PostAnalyzer, "classify_store", slow)

    async def run():
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await asyncio.gather(
                c.post(f"/posts/manual/{USER}", json=BODY),
                c.post(f"/posts/manual/{USER}", json=BODY),
            )

    codes = sorted(r.status_code for r in asyncio.run(run()))
    assert codes == [201, 409]
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM posts WHERE post_type = 'manual'").fetchone()[0] == 1
    conn.close()


class _FakeCompletions:
    def __init__(self, content=None, exc=None):
        self.content, self.exc, self.kwargs = content, exc, None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        if self.exc:
            raise self.exc
        msg = type("M", (), {"content": self.content})
        return type("R", (), {"choices": [type("C", (), {"message": msg})]})


def _analyzer_with(monkeypatch, completions):
    monkeypatch.setattr(Config, "OPENROUTER_API_KEY", "test-key")
    a = PostAnalyzer.__new__(PostAnalyzer)
    import logging
    a.logger = logging.getLogger("test")
    a.model = "m"
    a.extra_body = {}
    chat = type("Chat", (), {"completions": completions})
    client = type("Client", (), {"chat": chat, "with_options": lambda self, **kw: self})()
    a.client = client
    return a


@pytest.mark.parametrize("content,exc,expected", [
    ('{"parsed_category":"火鍋"}', None, "火鍋"),
    ('{"parsed_category":"拉麵店"}', None, None),
    ("not json", None, None),
    ('["火鍋"]', None, None),
    (None, RuntimeError("boom"), None),
])
def test_classify_store_validates_llm_output(monkeypatch, content, exc, expected):
    import asyncio
    comp = _FakeCompletions(content, exc)
    a = _analyzer_with(monkeypatch, comp)
    assert asyncio.run(a.classify_store("某店", "台北市")) == expected
