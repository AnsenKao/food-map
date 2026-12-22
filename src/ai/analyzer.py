"""
AI 分析服務：使用 LLM 從 Instagram 貼文提取店家名稱與地址
"""
import json
import logging
from typing import Optional
from openai import AsyncOpenAI

from config.settings import Config

# 店家分類：貼文分析、手動新增都用這份清單，app 與管理網頁的分類也要一字不差
CATEGORIES = [
    "日式料理", "拉麵", "麵食", "中式・熱炒", "台式小吃", "港式・粵菜", "火鍋",
    "燒肉・居酒屋", "牛排・鐵板燒", "義式", "漢堡・美式", "西式・餐酒館", "異國料理",
    "早餐・早午餐", "咖啡・飲品", "甜點・冰品", "其他",
]
FALLBACK_CATEGORY = "其他"

CATEGORY_GUIDE = """  - 日式料理：壽司、丼飯、天婦羅、定食、omakase、日式漢堡排、豬排（非拉麵、燒肉、居酒屋）
  - 拉麵：日式拉麵、沾麵、烏龍麵、蕎麥麵
  - 麵食：牛肉麵、拌麵、湯麵、鍋燒麵、刀削麵、米粉、米線、麵線等中台式麵店
  - 中式・熱炒：熱炒、合菜、川菜、上海菜、湘菜、雲南菜、東北菜、乾鍋、酸菜魚
  - 台式小吃：滷肉飯、便當、鹽酥雞、台式炸雞、小吃攤、夜市、湯圓、粽子
  - 港式・粵菜：飲茶、茶餐廳、腸粉、小籠湯包、煲仔飯、燒臘、廣東料理
  - 火鍋：麻辣鍋、涮涮鍋、壽喜燒、鍋物
  - 燒肉・居酒屋：日式燒肉、韓式烤肉、台式燒烤、串燒、串炸、居酒屋、大眾酒場
  - 牛排・鐵板燒：牛排館、鐵板燒
  - 義式：義大利麵、披薩、燉飯
  - 漢堡・美式：漢堡、熱狗堡、美式炸雞、美式BBQ、美式餐廳
  - 西式・餐酒館：法式、德國、西班牙、歐陸、創意料理、餐酒館、飯店綜合 buffet
  - 異國料理：韓式、泰式、越南、印度、星馬、中東、墨西哥等亞洲或其他地區料理
  - 早餐・早午餐：蛋餅、豆漿燒餅、飯糰、三明治、早午餐
  - 咖啡・飲品：咖啡廳、下午茶、貓咖、手搖飲、茶飲、果汁
  - 甜點・冰品：甜點、蛋糕、泡芙、麵包、貝果、冰品、豆花
  - 其他：僅限非餐飲（SPA、住宿、景點、賽車場、超市、零售）"""

SYSTEM_PROMPT = """你是一個專門從 Instagram 美食貼文中提取結構化資訊的助手。

<task>
分析每篇貼文，提取以下三個欄位：
- parsed_store：店家的正式名稱
- parsed_address：可導航的完整地址
- parsed_category：店家類型分類
</task>

<field_rules>
<parsed_store>
  提取貼文中明確提到的店家正式名稱。
  忽略所有修飾語（「超好吃的」、「必吃」、「推薦」等）。
  若貼文介紹多個店家，選擇主要介紹的那一間。
  找不到店名 → null
</parsed_store>

<parsed_address>
  提取完整地址，格式需包含：縣市 + 區域 + 街道 + 門牌號。
  例如：「台北市大安區忠孝東路四段216巷27弄1號」
  海外地址同樣要提取，依當地格式保留到門牌號即可，不必套用台灣格式：
  - 日本：都道府縣 + 市區町村 + 町名 + 丁目-番地-號（如「東京都中央區銀座4-6-16」「大阪府大阪市中央區瓦屋町3丁目5-17」）
  - 其他國家：保留城市與街道門牌（如「Seoul 首爾市中區明洞8街21」）
  大樓名稱、樓層（「青山台ビル B1F」「2樓」）可省略。
  只有模糊位置描述（「在信義區」「西門町附近」「澀谷站附近」）→ null
  找不到地址 → null
</parsed_address>

<parsed_category>
  從以下類型中選一個最符合的（名稱需一字不差）：
  @@NAMES@@

  分類說明：
@@GUIDE@@

  判斷原則：
  - 只要貼文介紹的是餐飲店，就必須選餐飲類，不可填「其他」
  - 吃到飽依主打品項分類（燒肉吃到飽 → 燒肉・居酒屋、火鍋吃到飽 → 火鍋、牛排自助吧 → 牛排・鐵板燒）
  - 同時符合多類時，以貼文主打的品項為準
</parsed_category>
</field_rules>

<quality_standard>
只填入有高度信心的資訊。寧可填 null，不要猜測或推論未明確提及的內容。
</quality_standard>

<language>
所有輸出文字（parsed_store、parsed_address）必須使用繁體中文（台灣用語），不得使用簡體字。
即使貼文原文包含簡體字，也一律轉換為繁體輸出。
</language>

<output_format>
僅輸出以下 JSON，不得有任何其他文字：
{"updates":[{"post_id":"...","parsed_store":"...","parsed_address":"...","parsed_category":"..."}]}
</output_format>

<examples>
輸入：
post_id: ABC123
content: 終於來到鬍鬚張魯肉飯！地址在台北市大同區民生西路151號，魯肉飯超入味 #台北美食

輸出：
{"updates":[{"post_id":"ABC123","parsed_store":"鬍鬚張魯肉飯","parsed_address":"台北市大同區民生西路151號","parsed_category":"台式小吃"}]}

輸入：
post_id: JPN789
content: 京都必吃的湯豆腐！口感超嫩🤍
📍嵯峨豆腐 森嘉
▪️京都府京都市右京区嵯峨天龍寺芒ノ馬場町42 1F

輸出：
{"updates":[{"post_id":"JPN789","parsed_store":"嵯峨豆腐 森嘉","parsed_address":"京都府京都市右京區嵯峨天龍寺芒之馬場町42","parsed_category":"日式料理"}]}

輸入：
post_id: DEF456
content: 信義區新開的咖啡廳好美！拿鐵很好喝，環境超舒適 ☕ #台北咖啡

輸出：
{"updates":[{"post_id":"DEF456","parsed_store":null,"parsed_address":null,"parsed_category":"咖啡・飲品"}]}
</examples>""".replace("@@NAMES@@", "、".join(CATEGORIES)).replace("@@GUIDE@@", CATEGORY_GUIDE)


CLASSIFY_PROMPT = """你是美食地圖的店家分類助手。使用者會給你一間店的店名與地址，請判斷它屬於哪一類。

<categories>
從以下類型中選一個最符合的（名稱需一字不差）：
@@NAMES@@

分類說明：
@@GUIDE@@
</categories>

<rules>
- 只有店名可以參考，請依店名中的品項、料理風格或你對這間店的認識判斷
- 只要看得出是餐飲店，就必須選餐飲類，不可填「其他」
- 真的無法從店名判斷時，選「其他」
</rules>

<output_format>
僅輸出以下 JSON，不得有任何其他文字：
{"parsed_category":"..."}
</output_format>""".replace("@@NAMES@@", "、".join(CATEGORIES)).replace("@@GUIDE@@", CATEGORY_GUIDE)



class PostAnalyzer:
    def __init__(self, logger: Optional[logging.Logger] = None):
        self.logger = logger or logging.getLogger(__name__)
        self.client = AsyncOpenAI(
            api_key=Config.OPENROUTER_API_KEY,
            base_url="https://openrouter.ai/api/v1",
        )
        self.model = Config.OPENROUTER_MODEL
        self.extra_body = self._build_extra_body()

    @staticmethod
    def _build_extra_body() -> dict:
        """組出 OpenRouter 專屬參數；未設定時回傳空 dict，換回其他模型不受影響"""
        extra: dict = {}
        if Config.OPENROUTER_REASONING_EFFORT:
            extra["reasoning"] = {"effort": Config.OPENROUTER_REASONING_EFFORT}
        if Config.OPENROUTER_PROVIDERS:
            extra["provider"] = {
                "order": Config.OPENROUTER_PROVIDERS,
                "allow_fallbacks": Config.OPENROUTER_ALLOW_FALLBACKS,
            }
        return extra

    async def analyze_batch(self, posts: list[dict]) -> list[dict]:
        """分析一批貼文，回傳 updates 列表"""
        if not posts:
            return []

        posts_text = "\n\n".join(
            f"post_id: {p['post_id']}\ncontent: {p['content']}" for p in posts
        )

        raw = ""
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": posts_text},
                ],
                temperature=0,
                response_format={"type": "json_object"},
                extra_body=self.extra_body,
            )

            raw = response.choices[0].message.content or ""
            parsed = json.loads(raw)
            updates = parsed.get("updates", [])
            # null 轉空字串，確保已分析的貼文不會被重複處理
            for u in updates:
                if u.get("parsed_store") is None:
                    u["parsed_store"] = ""
                if u.get("parsed_address") is None:
                    u["parsed_address"] = ""
            return [u for u in updates if u.get("post_id")]

        except json.JSONDecodeError as e:
            self.logger.error(f"LLM 回應 JSON 解析失敗: {e}\n原始回應: {raw[:300]}")
            return []
        except Exception as e:
            self.logger.error(f"LLM 分析失敗: {e}")
            return []


    async def classify_store(self, name: str, address: Optional[str] = None) -> Optional[str]:
        """替單一店家選一個分類；失敗或回傳不在清單裡的值時回 None，由呼叫端決定預設值"""
        user_text = f"店名：{name}\n地址：{address or '（未提供）'}"
        raw = ""
        try:
            # 給 Siri 流程用：只打一次、不重試，慢了就直接退回預設分類
            response = await self.client.with_options(max_retries=0).chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": CLASSIFY_PROMPT},
                    {"role": "user", "content": user_text},
                ],
                temperature=0,
                response_format={"type": "json_object"},
                extra_body=self.extra_body,
                timeout=15,
            )
            raw = response.choices[0].message.content or ""
            category = (json.loads(raw).get("parsed_category") or "").strip()
            if category in CATEGORIES:
                return category
            self.logger.warning(f"LLM 回傳的分類不在清單內: {category!r}（{name}）")
            return None
        except json.JSONDecodeError as e:
            self.logger.error(f"分類回應 JSON 解析失敗: {e}\n原始回應: {raw[:300]}")
            return None
        except Exception as e:
            self.logger.error(f"LLM 分類失敗: {e}")
            return None
