"""
FastAPI 應用程式 - Instagram 貼文提取器 API
展示如何將模組化的 Instagram 提取器整合到 FastAPI 中
"""
import sys
import os
from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, HTMLResponse
from pydantic import BaseModel, Field, field_validator
from typing import Optional, List
import asyncio
import glob
import logging
import re
import threading
from concurrent.futures import Future
from contextlib import asynccontextmanager
import instaloader

# 添加專案根目錄到 Python 路徑
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 導入我們的模組
from src.instagram.extractor import InstagramExtractor
from src.instagram.auth import LoginUnavailableError, SessionInvalidError
from src.models.models import PostData, ExtractResult, UserProfile
from src.ai.analyzer import PostAnalyzer, CATEGORIES, FALLBACK_CATEGORY
from config.settings import Config

# 設定日誌
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# 全域變數存儲提取器實例
extractor_instances = {}

# 會連 Instagram 的端點（登入、抓取、個人檔案）都寫成一般的 def：FastAPI 會丟到執行緒池跑，
# 等 IG 回應時不會卡住其他請求。也因此同一件事可能同時被呼叫，要靠下面這些鎖避免重複。
extractor_lock = threading.Lock()
login_locks: dict[str, threading.Lock] = {}
running_extracts: dict[str, Future] = {}
running_extracts_lock = threading.Lock()


def login_lock(username: str) -> threading.Lock:
    """同一位使用者的登入排隊：第二個請求等第一個登入完，直接沿用結果，不會對 IG 連登兩次"""
    return login_locks.setdefault(username, threading.Lock())


def extract_once(username: str, extractor: InstagramExtractor) -> ExtractResult:
    """抓取儲存貼文；同一位使用者已經有一次在跑時，等那一次的結果，不再另外打 IG"""
    with running_extracts_lock:
        future = running_extracts.get(username)
        is_owner = future is None
        if is_owner:
            future = running_extracts[username] = Future()
    if not is_owner:
        logger.info(f"{username} 的抓取已在進行中，等待同一次的結果")
        return future.result()
    try:
        result = extractor.extract_saved_posts()
        future.set_result(result)
        return result
    except BaseException as e:
        future.set_exception(e)
        raise
    finally:
        with running_extracts_lock:
            running_extracts.pop(username, None)

# Pydantic 模型
class LoginRequest(BaseModel):
    username: str
    password: Optional[str] = None
    use_saved_session: bool = True

class TwoFactorRequest(BaseModel):
    two_factor_code: str

class SearchRequest(BaseModel):
    keyword: str
    limit: Optional[int] = 100

class UpdatePostRequest(BaseModel):
    post_id: str
    parsed_store: Optional[str] = None
    parsed_address: Optional[str] = None
    parsed_category: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None

class BatchUpdatePostRequest(BaseModel):
    updates: List[UpdatePostRequest]

class DeletePostRequest(BaseModel):
    post_id: str
    unsave_from_instagram: bool = True

class BatchDeletePostRequest(BaseModel):
    post_ids: List[str]
    unsave_from_instagram: bool = True

class RestorePostRequest(BaseModel):
    post_id: str

class VisitRequest(BaseModel):
    post_id: str
    visited_at: Optional[str] = None  # ISO8601，None 時由 server 產生

class ManualPostRequest(BaseModel):
    """手動新增店家（App 用 Siri／MapKit 查到並跟使用者確認過的地點）"""
    parsed_store: str = Field(min_length=1, max_length=200)
    parsed_address: str = Field(min_length=1, max_length=500)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    parsed_category: Optional[str] = None  # 沒帶就由後端用 LLM 從 CATEGORIES 選一個
    force: bool = False  # 使用者看過重複提示後仍要加入

    @field_validator("parsed_store", "parsed_address")
    @classmethod
    def _strip_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("不可為空白")
        return v

    @field_validator("parsed_category")
    @classmethod
    def _check_category(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        v = v.strip()
        if v not in CATEGORIES:
            raise ValueError(f"分類必須是以下其中之一：{'、'.join(CATEGORIES)}")
        return v

# 應用程式生命週期管理
@asynccontextmanager
async def lifespan(app: FastAPI):
    # 啟動時
    logger.info("FastAPI 應用程式啟動")
    yield
    # 關閉時
    logger.info("正在清理資源...")
    for extractor in extractor_instances.values():
        try:
            extractor.close()
        except Exception as e:
            logger.error(f"清理提取器時發生錯誤: {e}")
    extractor_instances.clear()
    logger.info("FastAPI 應用程式關閉")

# Instagram 使用者名稱的合法格式；也避免名稱被拿去組出奇怪的資料庫路徑
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")

def user_database_exists(username: str) -> bool:
    """這個使用者是否已經有資料庫（也就是登入過）"""
    return bool(USERNAME_RE.match(username)) and os.path.exists(Config.get_database_path(username))

async def require_known_user(request: Request):
    """網址裡的 {username} 必須是登入過的使用者。

    資料庫只在 /login 建立；其他端點遇到不存在的使用者一律 404，
    否則打錯名字就會憑空建出一個空資料庫。
    """
    username = request.path_params.get("username")
    if username is None or user_database_exists(username):
        return
    # app 啟動時用 /session 判斷要不要登入，沒登入過的使用者要回 success: false 而不是 404
    if request.url.path.startswith("/session/"):
        return
    raise HTTPException(status_code=404, detail=f"找不到使用者 {username}，請先登入")

# 建立 FastAPI 應用程式
app = FastAPI(
    title="Instagram 貼文提取器 API",
    description="用於提取和管理 Instagram 儲存貼文的 RESTful API",
    version="1.0.0",
    lifespan=lifespan,
    dependencies=[Depends(require_known_user)]
)

# 回應壓縮：管理網頁的清單帶完整貼文內文，壓縮後小很多
app.add_middleware(GZipMiddleware, minimum_size=1024)

# 依賴函數
def get_extractor(username: str, create: bool = False) -> InstagramExtractor:
    """獲取提取器實例；只有 create=True（登入流程）才會替新使用者建立資料庫"""
    if not create and not user_database_exists(username):
        # 資料庫檔被移除後，記憶體裡的舊實例也要丟掉，否則下一次查詢又會把空檔建回來
        extractor_instances.pop(username, None)
        raise HTTPException(status_code=404, detail=f"找不到使用者 {username}，請先登入")
    with extractor_lock:
        if username not in extractor_instances:
            extractor = InstagramExtractor(
                username=username,
                database_file=Config.get_database_path(username),
                logger=logger
            )
            # 建立當下就確保資料庫 schema 是最新的，不用等到 /login 才 migrate。
            # migrate 失敗就不要快取這個實例：否則之後每個查詢都會撞到缺欄位，
            # 而且要等到重啟才會再試一次。
            if not extractor.init_database():
                raise HTTPException(status_code=500, detail=f"{username} 的資料庫初始化失敗")
            extractor_instances[username] = extractor
        return extractor_instances[username]

# API 路由

@app.get("/")
async def root():
    """根路由"""
    return {
        "message": "Instagram 貼文提取器 API",
        "version": "1.0.0",
        "endpoints": {
            "login": "POST /login",
            "verify_2fa": "POST /verify-2fa/{username}",
            "profile": "GET /profile/{username}",
            "extract": "POST /extract/{username}",
            "posts": "GET /posts/{username}",
            "search": "POST /search/{username}",
            "status": "GET /status/{username}",
            "update_metadata": "PATCH /posts/update-metadata/{username} (批次更新)",
            "unparsed_posts": "GET /posts/unparsed/{username}",
            "parsed_posts": "GET /posts/parsed/{username}",
            "manage_posts": "GET /posts/manage/{username} (含未解析與已刪除)",
            "restore_post": "POST /posts/restore/{username}",
            "manual_post": "POST /posts/manual/{username} (手動新增店家)",
            "web": "GET /web (管理網頁)"
        }
    }

@app.get("/session/{username}")
def check_session(username: str):
    """檢查 server 端是否已有有效的 Instagram session（不需要密碼）"""
    if not user_database_exists(username):
        return {"success": False, "username": username}
    try:
        extractor = get_extractor(username)
        with login_lock(username):
            if extractor.auth_manager.is_logged_in:
                return {"success": True, "username": username}

            # 嘗試從磁碟載入已存 session
            try:
                session_file = extractor.auth_manager.session_file
                extractor.auth_manager.loader.load_session_from_file(username, session_file)
                extractor.auth_manager._is_logged_in = True
                logger.info(f"Session 從磁碟載入成功: {username}")
                return {"success": True, "username": username}
            except Exception:
                return {"success": False, "username": username}
    except Exception as e:
        logger.error(f"Session 檢查失敗: {e}")
        return {"success": False, "username": username}

@app.post("/verify-2fa/{username}")
def verify_2fa(username: str, request: TwoFactorRequest):
    """驗證 2FA 驗證碼"""
    try:
        extractor = get_extractor(username)

        with login_lock(username):
            # 檢查是否需要 2FA 驗證（此時用戶應該已嘗試過登入）
            if extractor.auth_manager.is_logged_in:
                return {
                    "success": True,
                    "message": "用戶已登入，無需 2FA 驗證",
                    "username": username
                }

            # 直接使用 2FA 驗證碼進行登入
            success = extractor.auth_manager.verify_2fa(request.two_factor_code)

        if success:
            return {
                "success": True,
                "message": "2FA 驗證成功",
                "username": username
            }
        else:
            raise HTTPException(status_code=401, detail="2FA 驗證失敗")

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"2FA 驗證時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"2FA 驗證時發生錯誤: {str(e)}")

@app.post("/login")
def login(request: LoginRequest):
    """登入 Instagram（唯一會替新使用者建立資料庫的端點）

    失敗時用狀態碼區分原因，App 靠這個決定要不要清掉存在手機裡的密碼：
    401 = 帳號或密碼錯誤；503 = IG 暫時無法登入（連線問題、要求安全驗證等），密碼不一定有錯。
    """
    if not USERNAME_RE.match(request.username):
        raise HTTPException(status_code=400, detail="使用者名稱格式不正確")
    try:
        extractor = get_extractor(request.username, create=True)

        # 初始化資料庫
        if not extractor.init_database():
            raise HTTPException(status_code=500, detail="資料庫初始化失敗")

        # 登入
        with login_lock(request.username):
            success = extractor.login(request.password)

        if success:
            return {
                "success": True,
                "message": f"成功登入使用者 {request.username}",
                "username": request.username
            }
        else:
            raise HTTPException(status_code=401, detail="帳號或密碼錯誤")

    except instaloader.exceptions.TwoFactorAuthRequiredException:
        return {
            "success": False,
            "needs_2fa": True,
            "message": "需要 2FA 驗證碼，請使用 POST /verify-2fa/{username} API 提交驗證碼",
            "username": request.username,
            "next_step": f"POST /verify-2fa/{request.username}"
        }
    except HTTPException:
        raise
    except LoginUnavailableError as e:
        raise HTTPException(status_code=503, detail=f"Instagram 暫時無法登入（{e}）")
    except Exception as e:
        logger.error(f"登入時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"登入時發生錯誤: {str(e)}")

@app.get("/profile/{username}")
def get_profile(username: str) -> UserProfile:
    """獲取使用者個人檔案"""
    try:
        extractor = get_extractor(username)
        
        if not extractor.auth_manager.is_logged_in:
            raise HTTPException(status_code=401, detail="尚未登入")
        
        profile_info = extractor.get_profile_info()
        
        if profile_info is None:
            raise HTTPException(status_code=404, detail="找不到使用者個人檔案")
        
        return profile_info
        
    except HTTPException:
        raise
    except SessionInvalidError as e:
        raise HTTPException(status_code=401, detail=f"Instagram session 已失效，請重新登入（{e}）")
    except Exception as e:
        logger.error(f"獲取個人檔案時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"獲取個人檔案時發生錯誤: {str(e)}")

@app.post("/extract/{username}")
async def extract_posts(username: str, background_tasks: BackgroundTasks):
    """提取儲存貼文（背景執行）"""
    try:
        extractor = get_extractor(username)
        
        if not extractor.auth_manager.is_logged_in:
            raise HTTPException(status_code=401, detail="尚未登入")
        
        # 提取所有儲存的貼文（無數量限制）
        
        # 在背景執行提取
        def extract_task():
            try:
                result = extract_once(username, extractor)
                logger.info(f"提取完成: {result.to_dict()}")
            except Exception as e:
                logger.error(f"背景提取失敗: {e}")
        
        background_tasks.add_task(extract_task)
        
        return {
            "success": True,
            "message": "開始提取儲存貼文，請稍後查看狀態",
            "username": username,
            "max_posts": "無限制"
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"啟動提取時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"啟動提取時發生錯誤: {str(e)}")

@app.post("/extract-sync/{username}")
def extract_posts_sync(username: str) -> ExtractResult:
    """提取儲存貼文（等抓完才回應；已有一次在跑時共用那次的結果）"""
    try:
        extractor = get_extractor(username)
        
        if not extractor.auth_manager.is_logged_in:
            raise HTTPException(status_code=401, detail="尚未登入")
        
        # 提取所有儲存的貼文（無數量限制）
        
        # 同步執行提取
        result = extract_once(username, extractor)

        if result.needs_relogin:
            raise HTTPException(status_code=401, detail=result.error)
        if not result.success:
            raise HTTPException(status_code=502, detail=result.error or "提取失敗")

        return result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"提取時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"提取時發生錯誤: {str(e)}")

@app.get("/posts/{username}")
async def get_posts(username: str, limit: Optional[int] = 100, offset: int = 0) -> List[PostData]:
    """獲取貼文列表"""
    try:
        extractor = get_extractor(username)
        posts = extractor.get_posts_from_db(limit=limit, offset=offset)
        return posts
        
    except Exception as e:
        logger.error(f"獲取貼文時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"獲取貼文時發生錯誤: {str(e)}")

@app.post("/search/{username}")
async def search_posts(username: str, request: SearchRequest) -> List[PostData]:
    """搜尋貼文"""
    try:
        extractor = get_extractor(username)
        posts = extractor.search_posts(request.keyword, request.limit)
        return posts
        
    except Exception as e:
        logger.error(f"搜尋貼文時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"搜尋貼文時發生錯誤: {str(e)}")

@app.get("/status/{username}")
async def get_status(username: str):
    """獲取提取器狀態"""
    try:
        extractor = get_extractor(username)
        
        posts_count = extractor.get_posts_count()
        is_logged_in = extractor.auth_manager.is_logged_in
        
        status = {
            "username": username,
            "is_logged_in": is_logged_in,
            "posts_count": posts_count,
            "database_file": extractor.db_manager.database_file,
        }
        
        return status
        
    except Exception as e:
        logger.error(f"獲取狀態時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"獲取狀態時發生錯誤: {str(e)}")

@app.delete("/logout/{username}")
async def logout(username: str):
    """登出並清理資源"""
    try:
        if username in extractor_instances:
            extractor = extractor_instances[username]
            extractor.close()
            del extractor_instances[username]
        
        return {
            "success": True,
            "message": f"已登出使用者 {username}"
        }
        
    except Exception as e:
        logger.error(f"登出時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"登出時發生錯誤: {str(e)}")

@app.patch("/posts/update-metadata/{username}")
async def update_post_metadata(username: str, request: BatchUpdatePostRequest):
    """批次更新貼文的店家和地址解析資訊"""
    try:
        extractor = get_extractor(username)
        
        # 轉換 Pydantic 模型為字典列表
        updates = []
        for update in request.updates:
            updates.append({
                "post_id": update.post_id,
                "parsed_store": update.parsed_store,
                "parsed_address": update.parsed_address,
                "parsed_category": update.parsed_category,
                "latitude": update.latitude,
                "longitude": update.longitude
            })
        
        # 執行批次更新
        result = extractor.batch_update_post_metadata(updates)
        
        if result["success_count"] > 0:
            return {
                "success": True,
                "message": f"批次更新完成: 成功 {result['success_count']} 篇，失敗 {result['failed_count']} 篇",
                "success_count": result["success_count"],
                "failed_count": result["failed_count"],
                "success_posts": result["success_posts"],
                "failed_posts": result["failed_posts"]
            }
        else:
            return {
                "success": False,
                "message": f"批次更新失敗: 所有 {result['failed_count']} 篇貼文都更新失敗",
                "success_count": result["success_count"],
                "failed_count": result["failed_count"],
                "success_posts": result["success_posts"],
                "failed_posts": result["failed_posts"]
            }
            
    except Exception as e:
        logger.error(f"批次更新貼文元數據時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"批次更新貼文元數據時發生錯誤: {str(e)}")

@app.get("/posts/unparsed/{username}")
async def get_unparsed_posts(username: str, limit: Optional[int] = 100, offset: int = 0):
    """獲取尚未解析店家和地址的貼文（只返回 post_id 和 content）"""
    try:
        extractor = get_extractor(username)
        
        unparsed_posts = extractor.get_unparsed_posts(limit=limit, offset=offset)
        
        return {
            "success": True,
            "count": len(unparsed_posts),
            "posts": unparsed_posts,
            "limit": limit,
            "offset": offset
        }
        
    except Exception as e:
        logger.error(f"獲取未解析貼文時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"獲取未解析貼文時發生錯誤: {str(e)}")

@app.get("/posts/parsed/{username}")
async def get_parsed_posts(username: str, limit: Optional[int] = None, offset: int = 0):
    """獲取已解析且地址不為空的貼文（返回 post_id, parsed_store, parsed_address）"""
    try:
        extractor = get_extractor(username)
        
        parsed_posts = extractor.get_parsed_posts(limit=limit, offset=offset)
        
        return {
            "success": True,
            "count": len(parsed_posts),
            "posts": parsed_posts,
            "limit": limit,
            "offset": offset
        }
        
    except Exception as e:
        logger.error(f"獲取已解析貼文時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"獲取已解析貼文時發生錯誤: {str(e)}")

@app.post("/posts/visit/{username}")
async def mark_visited(username: str, request: VisitRequest):
    """標記貼文為已到訪（寫入 visited_at）"""
    try:
        from datetime import datetime, timezone
        extractor = get_extractor(username)
        visited_at = request.visited_at or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        success = extractor.db_manager.update_visited_at(request.post_id, visited_at)
        if success:
            return {"success": True, "post_id": request.post_id, "visited_at": visited_at}
        else:
            raise HTTPException(status_code=404, detail=f"找不到貼文 ID: {request.post_id}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"標記到訪失敗: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/posts/visit/{username}")
async def unmark_visited(username: str, request: VisitRequest):
    """清除貼文的到訪記錄（visited_at = NULL）"""
    try:
        extractor = get_extractor(username)
        success = extractor.db_manager.update_visited_at(request.post_id, None)
        if success:
            return {"success": True, "post_id": request.post_id, "visited_at": None}
        else:
            raise HTTPException(status_code=404, detail=f"找不到貼文 ID: {request.post_id}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"清除到訪記錄失敗: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/posts/{username}")
async def delete_post(username: str, request: DeletePostRequest):
    """軟刪除指定 ID 的貼文（寫入 deleted_at，可用 /posts/restore 還原；Instagram 不支援程式化取消儲存）"""
    try:
        extractor = get_extractor(username)
        
        success = extractor.delete_post_by_id(
            post_id=request.post_id,
            unsave_from_instagram=request.unsave_from_instagram
        )
        
        if success:
            message = f"成功從資料庫刪除貼文 {request.post_id}"
            instagram_note = ""
            if request.unsave_from_instagram:
                instagram_note = "注意：Instagram API 不支援程式化取消儲存，請手動在 Instagram 上取消儲存此貼文"
            
            return {
                "success": True,
                "message": message,
                "post_id": request.post_id,
                "deleted_from_database": True,
                "instagram_unsave_requested": request.unsave_from_instagram,
                "instagram_note": instagram_note if instagram_note else "未要求取消 Instagram 儲存"
            }
        else:
            raise HTTPException(status_code=404, detail=f"找不到貼文 ID: {request.post_id}")
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"刪除貼文時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"刪除貼文時發生錯誤: {str(e)}")

@app.delete("/posts/batch/{username}")
async def batch_delete_posts(username: str, request: BatchDeletePostRequest):
    """批次軟刪除多個貼文（寫入 deleted_at；Instagram 不支援程式化取消儲存）"""
    try:
        extractor = get_extractor(username)
        
        results = extractor.batch_delete_posts(
            post_ids=request.post_ids,
            unsave_from_instagram=request.unsave_from_instagram
        )
        
        message = f"批次操作完成: 從資料庫刪除成功 {results['success_count']} 篇，失敗 {results['failed_count']} 篇"
        instagram_note = ""
        if request.unsave_from_instagram:
            instagram_note = "注意：Instagram API 不支援程式化取消儲存，請手動在 Instagram 上取消儲存這些貼文"
        
        return {
            "success": True,
            "message": message,
            "results": results,
            "deleted_from_database": True,
            "instagram_unsave_requested": request.unsave_from_instagram,
            "instagram_note": instagram_note if instagram_note else "未要求取消 Instagram 儲存"
        }
        
    except Exception as e:
        logger.error(f"批次刪除貼文時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"批次刪除貼文時發生錯誤: {str(e)}")

@app.post("/posts/restore/{username}")
async def restore_post(username: str, request: RestorePostRequest):
    """還原已軟刪除的貼文（deleted_at = NULL）"""
    try:
        extractor = get_extractor(username)
        if extractor.db_manager.restore_post(request.post_id):
            return {"success": True, "post_id": request.post_id}
        raise HTTPException(status_code=404, detail=f"找不到貼文 ID: {request.post_id}")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"還原貼文時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"還原貼文時發生錯誤: {str(e)}")

@app.post("/posts/manual/{username}", status_code=201)
async def create_manual_post(username: str, request: ManualPostRequest):
    """手動新增一間店（App 透過 Siri 加入、使用者已確認位置）。

    - 有可能重複的店（同名，或座標很接近）且沒帶 force 時回 409，detail 附上那些店，
      讓 App 問使用者要不要還是加入；確認後帶 force=true 再送一次。
    - 沒帶分類時由 LLM 從 17 個分類選一個；LLM 失敗就用「其他」，不讓新增失敗。
    - 成功回傳 201 與該筆資料（格式同 /posts/parsed 的一筆）。
    """
    extractor = get_extractor(username)
    db = extractor.db_manager
    # 同一位使用者的手動新增排隊處理：中間要等 LLM，App 逾時重送同一間店時，
    # 第二個請求要等第一個寫完再做重複檢查，才會拿到 409 而不是多寫一筆
    lock = manual_post_locks.setdefault(username, asyncio.Lock())
    async with lock:
        return await _create_manual_post(db, request)


manual_post_locks: dict[str, asyncio.Lock] = {}


async def _create_manual_post(db, request: ManualPostRequest):
    try:
        if not request.force:
            duplicates = db.find_duplicate_stores(request.parsed_store, request.latitude, request.longitude)
            if duplicates:
                return JSONResponse(status_code=409, content={"detail": {
                    "message": "已經有可能重複的店，確認仍要加入請帶 force=true",
                    "duplicates": duplicates[:5],
                }})

        category = request.parsed_category
        category_source = "request"
        if category is None:
            if Config.OPENROUTER_API_KEY:
                category = await PostAnalyzer(logger=logger).classify_store(
                    request.parsed_store, request.parsed_address)
            category_source = "llm" if category else "fallback"
            category = category or FALLBACK_CATEGORY

        post_id = db.insert_manual_post(
            name=request.parsed_store,
            address=request.parsed_address,
            latitude=request.latitude,
            longitude=request.longitude,
            category=category,
        )
        post = db.get_parsed_post(post_id)
        return {"success": True, "category_source": category_source, "post": post}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"手動新增店家時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"手動新增店家時發生錯誤: {str(e)}")

@app.get("/posts/manage/{username}")
async def get_manage_posts(username: str, post_id: Optional[str] = None):
    """管理網頁用：回傳所有貼文的完整欄位，包含沒有地址的與已軟刪除的。

    帶 post_id 時只回那一筆（網頁操作完用來更新單筆，不必整包重抓）。
    """
    try:
        extractor = get_extractor(username)
        posts = extractor.db_manager.get_manage_posts(post_id)
        return {"success": True, "count": len(posts), "posts": posts}
    except Exception as e:
        logger.error(f"獲取管理清單時發生錯誤: {e}")
        raise HTTPException(status_code=500, detail=f"獲取管理清單時發生錯誤: {str(e)}")

@app.get("/users")
async def list_users():
    """列出已有資料庫的使用者（管理網頁的使用者選單用）"""
    prefix, suffix = "food_map_", ".db"
    users = sorted(
        os.path.basename(path)[len(prefix):-len(suffix)]
        for path in glob.glob(os.path.join(Config.DATABASE_DIR, f"{prefix}*{suffix}"))
    )
    return {"success": True, "users": users}

WEB_INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html")

@app.get("/web", response_class=HTMLResponse)
async def web_index():
    """管理網頁（單一 HTML 檔，放在 api/ 底下所以跟程式碼一樣免重 build）"""
    with open(WEB_INDEX, encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-cache"})

# analyze 任務狀態追蹤
analyze_status: dict[str, dict] = {}

@app.post("/analyze/{username}")
async def analyze_posts(username: str, background_tasks: BackgroundTasks):
    """對未解析的貼文執行 AI 分析，提取店家名稱與地址（背景執行）"""
    if not Config.OPENROUTER_API_KEY:
        raise HTTPException(status_code=500, detail="OPENROUTER_API_KEY 未設定")

    if analyze_status.get(username, {}).get("running"):
        return {"success": False, "message": f"{username} 的分析任務已在執行中"}

    analyze_status[username] = {"running": True, "processed": 0, "updated": 0, "error": None}

    async def run_analysis():
        extractor = get_extractor(username)
        analyzer = PostAnalyzer(logger=logger)
        batch_size = Config.ANALYZE_BATCH_SIZE
        total_updated = 0
        # 迴圈靠「分析成功寫入 DB、該批離開待分析集合」推進；若連續數輪毫無進展
        # （API 失敗或 JSON 解析失敗，temperature=0 重試也會得到相同結果），
        # 就中止本輪，讓這批貼文維持未分析狀態，下次再重跑。
        max_stalls = 3
        stalls = 0

        try:
            while True:
                posts = extractor.get_unparsed_posts(limit=batch_size, offset=0)
                if not posts:
                    break

                logger.info(f"[analyze/{username}] 分析第 {total_updated + 1}~{total_updated + len(posts)} 篇")
                updates = await analyzer.analyze_batch(posts)

                updated_count = 0
                if updates:
                    for u in updates:
                        if not u.get("parsed_category"):
                            u["parsed_category"] = "其他"
                    result = extractor.batch_update_post_metadata(updates)
                    updated_count = result["success_count"]
                    total_updated += updated_count
                    analyze_status[username]["updated"] = total_updated
                    logger.info(f"[analyze/{username}] 更新 {updated_count} 筆，累計 {total_updated}")

                if updated_count > 0:
                    stalls = 0
                else:
                    stalls += 1
                    logger.warning(
                        f"[analyze/{username}] 本批未更新任何資料（{stalls}/{max_stalls}），"
                        f"post_id: {[p['post_id'] for p in posts]}"
                    )
                    if stalls >= max_stalls:
                        msg = f"連續 {max_stalls} 批無法分析，已中止；這批貼文維持未分析，下次會重跑"
                        logger.error(f"[analyze/{username}] {msg}")
                        analyze_status[username]["error"] = msg
                        break

                analyze_status[username]["processed"] = total_updated

        except Exception as e:
            logger.error(f"[analyze/{username}] 分析失敗: {e}")
            analyze_status[username]["error"] = str(e)
        finally:
            analyze_status[username]["running"] = False
            logger.info(f"[analyze/{username}] 完成，共更新 {total_updated} 筆")

    background_tasks.add_task(run_analysis)
    return {"success": True, "message": f"開始分析 {username} 的未解析貼文"}



@app.get("/analyze/{username}/status")
async def analyze_status_check(username: str):
    """查詢 AI 分析任務狀態"""
    status = analyze_status.get(username)
    if not status:
        return {"running": False, "processed": 0, "updated": 0, "error": None}
    return status


# 錯誤處理
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    logger.error(f"未處理的錯誤: {exc}")
    return JSONResponse(
        status_code=500,
        content={"detail": "內部伺服器錯誤"}
    )
