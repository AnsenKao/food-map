"""
重構後的 Instagram 貼文提取器 - 主要模組
使用模組化設計，將功能分離到不同的模組中
"""
import logging
from typing import Optional, List
from src.models.models import PostData, ExtractResult
from src.database.database import DatabaseManager
from src.instagram.auth import InstagramAuth, is_session_error
from src.instagram.profile import ProfileManager


class InstagramExtractor:
    """Instagram 貼文提取器類別 - 重構版本"""
    
    def __init__(self, 
                 username: str,
                 database_file: str = "food_map.db",
                 use_saved_session: bool = True,
                 logger: Optional[logging.Logger] = None):
        """
        初始化 Instagram 提取器
        
        Args:
            username: Instagram 使用者名稱
            database_file: 資料庫檔案路徑
            use_saved_session: 是否使用已保存的 session
            logger: 日誌記錄器
        """
        self.username = username
        self.logger = logger or self._setup_default_logger()
        
        # 初始化各個管理器
        self.db_manager = DatabaseManager(database_file, self.logger)
        self.auth_manager = InstagramAuth(username, use_saved_session, self.logger)
        self.profile_manager = ProfileManager(self.auth_manager, self.logger)
        
    def _setup_default_logger(self) -> logging.Logger:
        """設定預設日誌記錄器"""
        logger = logging.getLogger(__name__)
        if not logger.handlers:
            handler = logging.StreamHandler()
            formatter = logging.Formatter('[%(levelname)s] %(message)s')
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
        return logger
    
    def init_database(self) -> bool:
        """初始化資料庫"""
        return self.db_manager.init_database()
    
    def login(self, password: Optional[str] = None) -> bool:
        """登入 Instagram"""
        return self.auth_manager.login(password)
    
    def get_profile(self):
        """獲取個人檔案"""
        return self.profile_manager.get_profile()
    
    def get_profile_info(self):
        """獲取個人檔案資訊"""
        return self.profile_manager.get_profile_info()
    
    def extract_saved_posts(self) -> ExtractResult:
        """提取儲存貼文並直接存入資料庫"""
        if not self.auth_manager.is_logged_in:
            self.logger.error("尚未登入，無法提取貼文")
            return ExtractResult(success=False, username=self.username, error="未登入")
        
        # 顯示資料庫現有資料
        existing_count = self.db_manager.get_posts_count()
        self.logger.info(f"資料庫現有貼文: {existing_count} 篇")
        
        # 載入所有已處理的貼文 ID 到記憶體
        processed_set = self.db_manager.get_all_processed_ids()
        
        # 提取儲存貼文並直接存入資料庫
        self.logger.info("開始處理儲存貼文...")
        
        count = 0
        total_found = 0
        skipped_count = 0
        STOP_AFTER = 5  # 連續 N 筆都已存在就提早結束

        try:
            self.logger.info("開始處理儲存貼文...")
            consecutive_seen = 0

            for post in self.profile_manager.iter_saved_posts():
                total_found += 1

                if post.shortcode in processed_set:
                    skipped_count += 1
                    consecutive_seen += 1
                    if consecutive_seen >= STOP_AFTER:
                        self.logger.info(f"連續 {STOP_AFTER} 筆已存在，提早結束（共掃描 {total_found} 篇）")
                        break
                    continue

                consecutive_seen = 0

                try:
                    likes = post._node.get('edge_media_preview_like', {}) or {}
                    likes_count = likes.get('count', 0) or 0
                    comments_count = (post._node.get('edge_media_to_comment', {}) or {}).get('count', 0) or 0
                    self.logger.info(f"處理第 {count + 1} 篇新貼文:")
                    self.logger.info(f"       ID: {post.shortcode}")
                    owner = post._node.get('owner', {}) or {}
                    owner_username = owner.get('username') or owner.get('id', 'unknown')
                    self.logger.info(f"       作者: @{owner_username}")
                    self.logger.info(f"       時間: {post.date_utc}")
                    self.logger.info(f"       類型: {'影片' if post.is_video else '圖片'}")
                    self.logger.info(f"       互動: {likes_count:,} 讚, {comments_count:,} 留言")

                    if self.db_manager.save_post(post):
                        count += 1
                        processed_set.add(post.shortcode)
                        self.logger.info("       ✅ 已儲存到資料庫")
                        if post.caption:
                            preview = post.caption[:100] + "..." if len(post.caption) > 100 else post.caption
                            self.logger.info(f"       內容預覽: {preview}")
                        else:
                            self.logger.info("       內容預覽: （無文字內容）")
                    else:
                        self.logger.warning("       ⚠️ 跳過（可能重複）")

                except KeyboardInterrupt:
                    self.logger.info("使用者中斷處理")
                    break
                except Exception as e:
                    if is_session_error(e):
                        raise
                    import traceback
                    self.logger.error(f"       ❌ 處理失敗: {e}")
                    self.logger.error(traceback.format_exc())
                    continue
        
        except Exception as e:
            if is_session_error(e):
                self.profile_manager.clear_cache()
                self.auth_manager.invalidate_session(str(e))
                return self._relogin_result(str(e))
            self.logger.error(f"處理儲存貼文失敗: {e}")
            self.logger.error(f"錯誤類型: {type(e).__name__}")
            return ExtractResult(success=False, username=self.username, error=str(e))
        
        # 顯示處理結果
        final_count = self.db_manager.get_posts_count()
        # 用實際存下的筆數，不用總數相減：抓取期間使用者可能同時手動新增店家
        new_count = count
        
        result = ExtractResult(
            success=True,
            username=self.username,
            total_found=total_found,
            new_posts=new_count,
            skipped_posts=skipped_count,
            total_in_db=final_count
        )
        
        if new_count > 0:
            self.logger.info("處理完成！")
            self.logger.info(f"新增 {new_count} 篇貼文到資料庫")
            self.logger.info(f"資料庫總計: {final_count} 篇貼文")
            if skipped_count > 0:
                self.logger.info(f"跳過 {skipped_count} 篇已存在的貼文")
        elif total_found == 0:
            self.logger.info("沒有找到任何儲存的貼文")
        elif skipped_count == total_found:
            self.logger.info(f"所有 {total_found} 篇貼文都已在資料庫中")
        else:
            self.logger.info(f"找到 {total_found} 篇儲存貼文，但沒有新增任何資料")
        
        self.logger.info(f"資料庫檔案: {self.db_manager.database_file}")
        return result
    
    def _relogin_result(self, reason: str) -> ExtractResult:
        """session 失效時的回傳結果"""
        return ExtractResult(
            success=False,
            username=self.username,
            error=f"Instagram session 已失效，請重新登入（{reason}）",
            needs_relogin=True,
        )

    def get_posts_from_db(self, limit: Optional[int] = None, offset: int = 0) -> List[PostData]:
        """從資料庫獲取貼文資料"""
        return self.db_manager.get_posts(limit, offset)
    
    def search_posts(self, keyword: str, limit: Optional[int] = None) -> List[PostData]:
        """在資料庫中搜尋包含關鍵字的貼文"""
        return self.db_manager.search_posts(keyword, limit)
    
    def get_posts_count(self) -> int:
        """取得已處理的貼文數量"""
        return self.db_manager.get_posts_count()
    
    def update_post_metadata(self, post_id: str, parsed_store: Optional[str] = None, parsed_address: Optional[str] = None, parsed_category: Optional[str] = None) -> bool:
        """更新貼文的解析店家、地址和分類資訊"""
        return self.db_manager.update_post_metadata(post_id, parsed_store, parsed_address, parsed_category)
    
    def batch_update_post_metadata(self, updates: List[dict]) -> dict:
        """批次更新多個貼文的解析店家和地址資訊"""
        return self.db_manager.batch_update_post_metadata(updates)

    def get_unparsed_posts(self, limit: Optional[int] = None, offset: int = 0) -> List[dict]:
        """獲取尚未解析店家和地址的貼文"""
        return self.db_manager.get_unparsed_posts(limit, offset)
    
    def get_parsed_posts(self, limit: Optional[int] = None, offset: int = 0) -> List[dict]:
        """獲取已解析且地址不為空的貼文"""
        return self.db_manager.get_parsed_posts(limit, offset)
    
    def delete_post_by_id(self, post_id: str, unsave_from_instagram: bool = True) -> bool:
        """
        從資料庫刪除指定 ID 的貼文
        注意：Instagram API 不支援程式化取消儲存貼文，需要手動在 Instagram 上操作
        
        Args:
            post_id: 要刪除的貼文 ID (shortcode)
            unsave_from_instagram: 保留此參數用於向後相容，但目前無實際功能
            
        Returns:
            bool: 是否成功從資料庫刪除
        """
        try:
            # 提醒用戶需要手動取消儲存
            if unsave_from_instagram:
                self.logger.warning(f"Instagram API 不支援程式化取消儲存貼文 {post_id}，請手動在 Instagram 上取消儲存")
            
            # 從資料庫刪除
            if self.db_manager.delete_post_by_id(post_id):
                self.logger.info(f"成功從資料庫刪除貼文 {post_id}")
                return True
            else:
                return False
                
        except Exception as e:
            self.logger.error(f"刪除貼文 {post_id} 失敗: {e}")
            return False
    
    def batch_delete_posts(self, post_ids: List[str], unsave_from_instagram: bool = True) -> dict:
        """
        從資料庫批次刪除多個貼文
        注意：Instagram API 不支援程式化取消儲存貼文，需要手動在 Instagram 上操作
        
        Args:
            post_ids: 要刪除的貼文 ID 列表
            unsave_from_instagram: 保留此參數用於向後相容，但目前無實際功能
            
        Returns:
            包含成功、失敗數量和詳細結果的字典
        """
        results = {
            "success_count": 0,
            "failed_count": 0,
            "success_posts": [],
            "failed_posts": [],
            "instagram_unsave_note": "Instagram API 不支援程式化取消儲存，請手動操作"
        }
        
        try:
            # 提醒用戶需要手動取消儲存
            if unsave_from_instagram:
                self.logger.warning("Instagram API 不支援程式化取消儲存貼文，請手動在 Instagram 上取消儲存這些貼文")
            
            # 批次從資料庫刪除
            db_results = self.db_manager.batch_delete_posts(post_ids)
            
            # 合併結果
            results["success_count"] = db_results["success_count"]
            results["failed_count"] = db_results["failed_count"] 
            results["success_posts"] = db_results["success_posts"]
            results["failed_posts"] = db_results["failed_posts"]
            
            return results
            
        except Exception as e:
            self.logger.error(f"批次刪除貼文失敗: {e}")
            return {
                "success_count": 0,
                "failed_count": len(post_ids),
                "success_posts": [],
                "failed_posts": [{"post_id": "批次操作", "error": str(e)}],
                "instagram_unsave_note": "Instagram API 不支援程式化取消儲存，請手動操作"
            }
    
    def close(self):
        """清理資源"""
        self.auth_manager.close()
        self.db_manager.clear_cache()
        self.profile_manager.clear_cache()
