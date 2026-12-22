"""管理網頁（api/web/index.html）裡純邏輯的測試。

網頁沒有建置流程，所以直接把 index.html 裡「純邏輯開始／結束」之間的程式拿去 node 執行。
沒裝 node 的環境會跳過。
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

INDEX = Path(__file__).resolve().parent.parent / "api" / "web" / "index.html"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node")


def run_js(expression: str):
    """執行純邏輯區塊後，回傳 expression 的值。"""
    html = INDEX.read_text(encoding="utf-8")
    logic = html.split("// ---- 純邏輯開始", 1)[1].split("\n", 1)[1].split("// ---- 純邏輯結束", 1)[0]
    script = f"{logic}\nconsole.log(JSON.stringify({expression}));"
    done = subprocess.run([NODE, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def post(content="", store="", post_id="ABC123"):
    return json.dumps({"post_id": post_id, "parsed_store": store, "content": content}, ensure_ascii=False)


# ---- 沒有店名時顯示貼文開頭 ----

def test_preview_skips_blank_symbol_and_hashtag_lines():
    content = "\n👻👀\n#高雄美食 #高雄宵夜\n高雄新開幕！超強義大利麵\n.\n必收 #義大利麵\n第三行"
    assert run_js(f"captionPreview({post(content)})") == "高雄新開幕！超強義大利麵\n必收 #義大利麵"


@pytest.mark.parametrize("content", ["", "\n\n", "👻👀\n.\n#cat"])
def test_preview_is_empty_when_nothing_readable(content):
    assert run_js(f"captionPreview({post(content)})") == ""


def test_name_falls_back_from_store_to_caption_to_post_id():
    assert run_js(f"storeName({post('貼文內容', store='木華麥面')})") == "木華麥面"
    assert run_js(f"storeName({post('貼文內容')})") == "貼文內容"
    assert run_js(f"storeName({post('👻')})") == "ABC123"


def test_long_caption_name_is_cut_without_breaking_emoji():
    name = run_js(f"storeName({post('💙' * 19 + '🩵結尾')})")
    assert name == "💙" * 19 + "🩵…"


# ---- 地圖視角 ----

@pytest.mark.parametrize("change, expected", [
    ("{}", True),
    ("{tab: 'mapped'}", True),
    ("{tab: 'dup'}", False),
    ("{q: '拉麵'}", False),
    ("{cats: new Set(['拉麵'])}", False),
    ("{visited: 'yes'}", False),
    ("{source: 'ig'}", False),
])
def test_home_view_only_without_filters(change, expected):
    base = "{tab: 'all', q: '', cats: new Set(), visited: '', source: ''}"
    assert run_js(f"isUnfiltered(Object.assign({base}, {change}))") is expected


# ---- 合併圖釘 ----

def clusters(points, selected=None):
    """points: {id: (x, y)}，回傳每根圖釘包含的 id。"""
    groups = json.dumps([{"x": x, "y": y, "posts": [{"post_id": pid}]} for pid, (x, y) in points.items()])
    return run_js(f"clusterGroups({groups}, (g) => g, {json.dumps(selected)}).map((c) => c.flatMap((g) => g.posts.map((p) => p.post_id)))")


def test_close_pins_merge_and_far_pins_stay():
    assert clusters({"a": (0, 0), "b": (20, 0), "c": (200, 0)}) == [["a", "b"], ["c"]]


def test_pin_joins_the_nearest_cluster():
    assert clusters({"a": (0, 0), "b": (50, 0), "c": (30, 0)}) == [["a"], ["b", "c"]]


def test_selected_pin_is_never_merged():
    points = {"a": (0, 0), "b": (5, 0), "c": (10, 0)}
    assert clusters(points, selected="b") == [["a", "c"], ["b"]]
    assert clusters(points, selected="a") == [["a"], ["b", "c"]]


def test_every_pin_appears_exactly_once():
    points = {f"p{i}": (i * 7 % 300, i * 13 % 200) for i in range(120)}
    merged = clusters(points)
    assert sorted(pid for c in merged for pid in c) == sorted(points)
    assert len(merged) < len(points)
