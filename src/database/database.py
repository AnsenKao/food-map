"""
資料庫操作模組
處理所有與資料庫相關的操作
"""
import difflib
import math
import re
import sqlite3
import logging
import uuid
from datetime import datetime, timezone
from typing import Set, List, Optional
from urllib.parse import quote
import instaloader
from ..models.models import PostData


# ---------- 手動新增的重複判斷 ----------
# 寧可多問：判定重複只會讓 app 再問一次要不要加入（帶 force 就能照加），不會擋掉。
# 同一家店在 MapKit 與 Google 的座標常差幾十公尺，所以「很接近」抓 30 公尺。
DUP_NEAR_ANY_NAME_M = 30      # 不論店名，這麼近就當可能重複
DUP_NEAR_SIMILAR_NAME_M = 100  # 店名相似且在這個距離內


def store_name_key(name: Optional[str]) -> str:
    """店名比對用的正規化：去掉空白與常見標點、轉小寫（與 Google 地圖匯入腳本同規則）"""
    return re.sub(r"[\s\-‧·・．.｜|()（）【】\[\],，。!！&]", "", (name or "").lower())


def distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """兩點的球面距離（公尺）"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def match_reason(name: str, latitude: float, longitude: float, row: dict) -> Optional[str]:
    """判斷新店跟現有這筆是不是可能重複；是的話回傳原因（same_name / nearby），否則 None"""
    key, other = store_name_key(name), store_name_key(row.get("parsed_store"))
    if key and key == other:
        return "same_name"
    if row.get("latitude") is None or row.get("longitude") is None:
        return None
    meters = distance_m(latitude, longitude, row["latitude"], row["longitude"])
    if meters <= DUP_NEAR_ANY_NAME_M:
        return "nearby"
    if key and other and meters <= DUP_NEAR_SIMILAR_NAME_M:
        contains = len(min(key, other, key=len)) >= 3 and (key in other or other in key)
        if contains or difflib.SequenceMatcher(None, key, other).ratio() >= 0.75:
            return "nearby"
    return None


class DatabaseManager:
    """資料庫管理器"""
    
    def __init__(self, database_file: str, logger: Optional[logging.Logger] = None):
        """
        初始化資料庫管理器
        
        Args:
            database_file: 資料庫檔案路徑
            logger: 日誌記錄器
        """
        self.database_file = database_file
        self.logger = logger or self._setup_default_logger()
        self._processed_ids_cache: Optional[Set[str]] = None
    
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
        """初始化資料庫，建立 posts 表並確保包含所有必要欄位"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            # 檢查是否已有 posts 表
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='posts'")
            if cursor.fetchone():
                # 檢查是否需要添加新欄位
                cursor.execute("PRAGMA table_info(posts)")
                columns = [column[1] for column in cursor.fetchall()]
                
                # 如果沒有 parsed_store 欄位，添加它
                if 'parsed_store' not in columns:
                    cursor.execute('ALTER TABLE posts ADD COLUMN parsed_store TEXT')
                    self.logger.info("已添加 parsed_store 欄位")

                # 如果沒有 parsed_address 欄位，添加它
                if 'parsed_address' not in columns:
                    cursor.execute('ALTER TABLE posts ADD COLUMN parsed_address TEXT')
                    self.logger.info("已添加 parsed_address 欄位")

                # 如果沒有 parsed_category 欄位，添加它
                if 'parsed_category' not in columns:
                    cursor.execute('ALTER TABLE posts ADD COLUMN parsed_category TEXT')
                    self.logger.info("已添加 parsed_category 欄位")

                # 如果沒有 visited_at 欄位，添加它
                if 'visited_at' not in columns:
                    cursor.execute('ALTER TABLE posts ADD COLUMN visited_at DATETIME')
                    self.logger.info("已添加 visited_at 欄位")

                # 如果沒有 latitude/longitude 欄位，添加它們
                if 'latitude' not in columns:
                    cursor.execute('ALTER TABLE posts ADD COLUMN latitude REAL')
                    self.logger.info("已添加 latitude 欄位")

                if 'longitude' not in columns:
                    cursor.execute('ALTER TABLE posts ADD COLUMN longitude REAL')
                    self.logger.info("已添加 longitude 欄位")

                # 軟刪除：deleted_at 非 NULL 代表已刪除。資料列保留是為了讓抓取流程
                # 仍把它視為「已處理」，不會因為 IG 上還是已儲存就又抓回來。
                if 'deleted_at' not in columns:
                    cursor.execute('ALTER TABLE posts ADD COLUMN deleted_at DATETIME')
                    self.logger.info("已添加 deleted_at 欄位")

                # 補齊可能缺少的 index
                cursor.execute("SELECT name FROM sqlite_master WHERE type='index'")
                existing_indexes = {row[0] for row in cursor.fetchall()}
                missing_indexes = {
                    'idx_posts_author':          'CREATE INDEX idx_posts_author ON posts(author)',
                    'idx_posts_date':            'CREATE INDEX idx_posts_date ON posts(post_date)',
                    'idx_posts_type':            'CREATE INDEX idx_posts_type ON posts(post_type)',
                    'idx_posts_parsed_store':    'CREATE INDEX idx_posts_parsed_store ON posts(parsed_store)',
                    'idx_posts_parsed_address':  'CREATE INDEX idx_posts_parsed_address ON posts(parsed_address)',
                    'idx_posts_parsed_category': 'CREATE INDEX idx_posts_parsed_category ON posts(parsed_category)',
                    'idx_posts_visited_at':      'CREATE INDEX idx_posts_visited_at ON posts(visited_at)',
                    'idx_posts_deleted_at':      'CREATE INDEX idx_posts_deleted_at ON posts(deleted_at)',
                }
                for name, ddl in missing_indexes.items():
                    if name not in existing_indexes:
                        cursor.execute(ddl)
                        self.logger.info(f"已補建 index: {name}")

                # 補 updated_at 自動更新 trigger
                cursor.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name='update_posts_updated_at'")
                if not cursor.fetchone():
                    cursor.execute('''
                        CREATE TRIGGER update_posts_updated_at
                        AFTER UPDATE ON posts
                        FOR EACH ROW
                        BEGIN
                            UPDATE posts SET updated_at = CURRENT_TIMESTAMP WHERE post_id = NEW.post_id;
                        END
                    ''')
                    self.logger.info("已建立 updated_at 自動更新 trigger")

                self.logger.info(f"使用現有資料庫: {self.database_file}")
            else:
                # 建立包含所有欄位的新表
                cursor.execute('''
                    CREATE TABLE posts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        post_id TEXT UNIQUE NOT NULL,
                        author TEXT NOT NULL,
                        post_date DATETIME NOT NULL,
                        post_type TEXT NOT NULL,
                        likes INTEGER DEFAULT 0,
                        comments INTEGER DEFAULT 0,
                        url TEXT NOT NULL,
                        content TEXT NOT NULL,
                        parsed_store TEXT,
                        parsed_address TEXT,
                        parsed_category TEXT,
                        visited_at DATETIME,
                        latitude REAL,
                        longitude REAL,
                        deleted_at DATETIME,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                ''')
                
                # 建立索引
                cursor.execute('CREATE INDEX idx_posts_author ON posts(author)')
                cursor.execute('CREATE INDEX idx_posts_date ON posts(post_date)')
                cursor.execute('CREATE INDEX idx_posts_type ON posts(post_type)')
                cursor.execute('CREATE INDEX idx_posts_parsed_store ON posts(parsed_store)')
                cursor.execute('CREATE INDEX idx_posts_parsed_address ON posts(parsed_address)')
                cursor.execute('CREATE INDEX idx_posts_parsed_category ON posts(parsed_category)')
                cursor.execute('CREATE INDEX idx_posts_visited_at ON posts(visited_at)')
                cursor.execute('CREATE INDEX idx_posts_deleted_at ON posts(deleted_at)')

                # updated_at 自動更新 trigger
                cursor.execute('''
                    CREATE TRIGGER update_posts_updated_at
                    AFTER UPDATE ON posts
                    FOR EACH ROW
                    BEGIN
                        UPDATE posts SET updated_at = CURRENT_TIMESTAMP WHERE post_id = NEW.post_id;
                    END
                ''')

                self.logger.info(f"新資料庫已建立: {self.database_file}")
            
            conn.commit()
            conn.close()
            return True
        except Exception as e:
            self.logger.error(f"資料庫初始化失敗: {e}")
            return False
    
    def get_all_processed_ids(self) -> Set[str]:
        """一次性載入所有已處理的貼文 ID，回傳 set 用於快速查找"""
        if self._processed_ids_cache is not None:
            return self._processed_ids_cache
            
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            cursor.execute('SELECT post_id FROM posts')
            processed_ids = {row[0] for row in cursor.fetchall()}
            conn.close()
            
            self._processed_ids_cache = processed_ids
            self.logger.info(f"載入了 {len(processed_ids)} 個已處理貼文 ID 到記憶體")
            return processed_ids
        except Exception as e:
            self.logger.error(f"載入已處理 ID 失敗: {e}")
            return set()
    
    def save_post(self, post: instaloader.Post) -> bool:
        """將貼文資料儲存到資料庫"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            # 插入貼文資料
            likes = (post._node.get('edge_media_preview_like', {}) or {}).get('count', 0) or 0
            comments = (post._node.get('edge_media_to_comment', {}) or {}).get('count', 0) or 0
            owner = post._node.get('owner', {}) or {}
            owner_username = owner.get('username') or owner.get('id', 'unknown')
            cursor.execute('''
                INSERT INTO posts (post_id, author, post_date, post_type, likes, comments, url, content)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                post.shortcode,
                owner_username,
                post.date_utc.isoformat(),
                '影片' if post.is_video else '圖片',
                likes,
                comments,
                f"https://www.instagram.com/p/{post.shortcode}/",
                post.caption or ""
            ))
            
            conn.commit()
            conn.close()
            
            # 更新快取
            if self._processed_ids_cache is not None:
                self._processed_ids_cache.add(post.shortcode)
            
            return True
            
        except sqlite3.IntegrityError:
            # 貼文已存在
            return False
        except Exception as e:
            self.logger.error(f"資料庫儲存失敗: {e}")
            return False
    
    def get_posts_count(self) -> int:
        """取得已處理的貼文數量"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            cursor.execute('SELECT COUNT(*) FROM posts')
            count = cursor.fetchone()[0]
            conn.close()
            return count
        except Exception as e:
            self.logger.error(f"取得貼文數量失敗: {e}")
            return 0
    
    def get_posts(self, limit: Optional[int] = None, offset: int = 0) -> List[PostData]:
        """從資料庫獲取貼文資料"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            query = '''
                SELECT post_id, author, post_date, post_type, likes, comments, url, content, parsed_store, parsed_address, parsed_category, created_at, updated_at
                FROM posts
                WHERE deleted_at IS NULL
                ORDER BY post_date DESC
                LIMIT ? OFFSET ?
            '''
            cursor.execute(query, (limit if limit is not None else -1, offset))
            rows = cursor.fetchall()
            conn.close()

            posts = []
            for row in rows:
                posts.append(PostData(
                    post_id=row[0],
                    author=row[1],
                    post_date=row[2],
                    post_type=row[3],
                    likes=row[4],
                    comments=row[5],
                    url=row[6],
                    content=row[7],
                    parsed_store=row[8],
                    parsed_address=row[9],
                    parsed_category=row[10],
                    created_at=row[11],
                    updated_at=row[12]
                ))
            
            return posts
            
        except Exception as e:
            self.logger.error(f"從資料庫獲取貼文失敗: {e}")
            return []
    
    def search_posts(self, keyword: str, limit: Optional[int] = None) -> List[PostData]:
        """在資料庫中搜尋包含關鍵字的貼文"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            query = '''
                SELECT post_id, author, post_date, post_type, likes, comments, url, content, parsed_store, parsed_address, parsed_category, created_at, updated_at
                FROM posts
                WHERE (content LIKE ? OR author LIKE ?) AND deleted_at IS NULL
                ORDER BY post_date DESC
            '''

            search_term = f'%{keyword}%'
            if limit is not None:
                query += ' LIMIT ?'
                cursor.execute(query, (search_term, search_term, limit))
            else:
                cursor.execute(query, (search_term, search_term))
            rows = cursor.fetchall()
            conn.close()

            posts = []
            for row in rows:
                posts.append(PostData(
                    post_id=row[0],
                    author=row[1],
                    post_date=row[2],
                    post_type=row[3],
                    likes=row[4],
                    comments=row[5],
                    url=row[6],
                    content=row[7],
                    parsed_store=row[8],
                    parsed_address=row[9],
                    parsed_category=row[10],
                    created_at=row[11],
                    updated_at=row[12]
                ))
            
            return posts
            
        except Exception as e:
            self.logger.error(f"搜尋貼文失敗: {e}")
            return []
    
    def update_post_metadata(self, post_id: str, parsed_store: Optional[str] = None, parsed_address: Optional[str] = None, parsed_category: Optional[str] = None) -> bool:
        """更新貼文的 parsed_store、parsed_address 和 parsed_category 欄位"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            # 構建動態 SQL 更新語句
            update_fields = []
            params = []
            
            if parsed_store is not None:
                update_fields.append("parsed_store = ?")
                params.append(parsed_store)
            
            if parsed_address is not None:
                update_fields.append("parsed_address = ?")
                params.append(parsed_address)
                # 地址變了，舊座標就不再正確：清掉讓 app 下次同步重新定位
                # （SET 右側讀到的是更新前的值，所以這裡比的是舊地址）
                update_fields.append("latitude = CASE WHEN parsed_address IS ? THEN latitude ELSE NULL END")
                params.append(parsed_address)
                update_fields.append("longitude = CASE WHEN parsed_address IS ? THEN longitude ELSE NULL END")
                params.append(parsed_address)

            if parsed_category is not None:
                update_fields.append("parsed_category = ?")
                params.append(parsed_category)

            if not update_fields:
                self.logger.warning("沒有提供要更新的欄位")
                return False

            # 始終更新 updated_at 欄位
            update_fields.append("updated_at = CURRENT_TIMESTAMP")
            params.append(post_id)

            sql = f"UPDATE posts SET {', '.join(update_fields)} WHERE post_id = ?"

            cursor.execute(sql, params)
            rows_affected = cursor.rowcount
            
            conn.commit()
            conn.close()
            
            if rows_affected > 0:
                self.logger.info(f"成功更新貼文 {post_id} 的元數據")
                return True
            else:
                self.logger.warning(f"找不到貼文 ID: {post_id}")
                return False
                
        except Exception as e:
            self.logger.error(f"更新貼文元數據失敗: {e}")
            return False
    
    def get_unparsed_posts(self, limit: Optional[int] = None, offset: int = 0) -> List[dict]:
        """獲取尚未解析店家和地址的貼文，只返回 post_id 和 content"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            # 查詢 parsed_store 和 parsed_address 都為 NULL 的貼文
            base_query = """
                SELECT post_id, content 
                FROM posts 
                WHERE (parsed_store IS NULL OR parsed_store = '') 
                  AND parsed_address IS NULL
                  AND deleted_at IS NULL
                ORDER BY post_date DESC
            """
            
            if limit is not None:
                query = f"{base_query} LIMIT ? OFFSET ?"
                cursor.execute(query, (limit, offset))
            else:
                query = f"{base_query} OFFSET ?"
                cursor.execute(query, (offset,))
            
            rows = cursor.fetchall()
            conn.close()
            
            # 返回字典格式的結果
            results = []
            for row in rows:
                results.append({
                    'post_id': row[0],
                    'content': row[1]
                })
            
            return results
            
        except Exception as e:
            self.logger.error(f"獲取未解析貼文失敗: {e}")
            return []

    def batch_update_post_metadata(self, updates: List[dict]) -> dict:
        """批次更新多個貼文的 parsed_store、parsed_address 和 parsed_category 欄位

        Args:
            updates: 包含更新資料的字典列表，每個字典包含 post_id, parsed_store, parsed_address, parsed_category
            
        Returns:
            包含成功、失敗數量和詳細結果的字典
        """
        results = {
            "success_count": 0,
            "failed_count": 0,
            "success_posts": [],
            "failed_posts": []
        }
        
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            for update in updates:
                post_id = update.get("post_id")
                parsed_store = update.get("parsed_store")
                parsed_address = update.get("parsed_address")
                parsed_category = update.get("parsed_category")
                latitude = update.get("latitude")
                longitude = update.get("longitude")

                if not post_id:
                    results["failed_count"] += 1
                    results["failed_posts"].append({
                        "post_id": post_id,
                        "error": "缺少 post_id"
                    })
                    continue

                # 構建動態 SQL 更新語句
                update_fields = []
                params = []

                if parsed_store is not None:
                    update_fields.append("parsed_store = ?")
                    params.append(parsed_store)

                if parsed_address is not None:
                    update_fields.append("parsed_address = ?")
                    params.append(parsed_address)

                if parsed_category is not None:
                    update_fields.append("parsed_category = ?")
                    params.append(parsed_category)

                if latitude is not None:
                    update_fields.append("latitude = ?")
                    params.append(latitude)
                elif parsed_address is not None:
                    # 地址變了又沒附新座標：清掉舊座標讓 app 下次同步重新定位
                    # （SET 右側讀到的是更新前的值，所以這裡比的是舊地址）
                    update_fields.append("latitude = CASE WHEN parsed_address IS ? THEN latitude ELSE NULL END")
                    params.append(parsed_address)

                if longitude is not None:
                    update_fields.append("longitude = ?")
                    params.append(longitude)
                elif parsed_address is not None:
                    update_fields.append("longitude = CASE WHEN parsed_address IS ? THEN longitude ELSE NULL END")
                    params.append(parsed_address)

                if not update_fields:
                    results["failed_count"] += 1
                    results["failed_posts"].append({
                        "post_id": post_id,
                        "error": "沒有提供要更新的欄位"
                    })
                    continue
                
                # 始終更新 updated_at 欄位
                update_fields.append("updated_at = CURRENT_TIMESTAMP")
                params.append(post_id)
                
                sql = f"UPDATE posts SET {', '.join(update_fields)} WHERE post_id = ?"
                
                try:
                    cursor.execute(sql, params)
                    rows_affected = cursor.rowcount
                    
                    if rows_affected > 0:
                        results["success_count"] += 1
                        results["success_posts"].append({
                            "post_id": post_id,
                            "parsed_store": parsed_store,
                            "parsed_address": parsed_address,
                            "parsed_category": parsed_category
                        })
                        self.logger.info(f"成功更新貼文 {post_id}")
                    else:
                        results["failed_count"] += 1
                        results["failed_posts"].append({
                            "post_id": post_id,
                            "error": "找不到該貼文 ID"
                        })
                        
                except Exception as e:
                    results["failed_count"] += 1
                    results["failed_posts"].append({
                        "post_id": post_id,
                        "error": str(e)
                    })
                    self.logger.error(f"更新貼文 {post_id} 失敗: {e}")
            
            conn.commit()
            conn.close()
            
            self.logger.info(f"批次更新完成: 成功 {results['success_count']} 篇，失敗 {results['failed_count']} 篇")
            return results
                
        except Exception as e:
            self.logger.error(f"批次更新貼文元數據失敗: {e}")
            return {
                "success_count": 0,
                "failed_count": len(updates),
                "success_posts": [],
                "failed_posts": [{"post_id": "批次操作", "error": str(e)}]
            }
    
    def get_parsed_posts(self, limit: Optional[int] = None, offset: int = 0,
                         post_id: Optional[str] = None) -> List[dict]:
        """獲取已解析且地址不為空的貼文，返回 post_id, parsed_store, parsed_address, created_at

        帶 post_id 時只查那一筆。
        """
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()

            # 查詢 parsed_address 不為 NULL 且不為空字串的貼文
            base_query = """
                SELECT post_id, parsed_store, parsed_address, parsed_category, visited_at, created_at, latitude, longitude
                FROM posts
                WHERE parsed_address IS NOT NULL AND parsed_address != ''
                  AND deleted_at IS NULL
                  AND (? IS NULL OR post_id = ?)
                ORDER BY created_at DESC, id DESC
            """

            if limit is not None:
                query = f"{base_query} LIMIT ? OFFSET ?"
                cursor.execute(query, (post_id, post_id, limit, offset))
            else:
                cursor.execute(base_query, (post_id, post_id))

            rows = cursor.fetchall()
            conn.close()

            # 返回字典格式的結果
            results = []
            for row in rows:
                # 將 SQLite DATETIME 轉為 ISO8601 格式供 iOS 解析
                # visited_at 可能已帶 Z（由 API 寫入），created_at 由 SQLite CURRENT_TIMESTAMP 產生（不帶 Z）
                def to_iso(val):
                    if not val:
                        return None
                    val = val.replace(' ', 'T')
                    return val if val.endswith('Z') else val + 'Z'
                visited_at  = to_iso(row[4])
                created_at  = to_iso(row[5])
                results.append({
                    'post_id': row[0],
                    'parsed_store': row[1],
                    'parsed_address': row[2],
                    'parsed_category': row[3],
                    'visited_at': visited_at,
                    'created_at': created_at,
                    'latitude': row[6],
                    'longitude': row[7]
                })

            return results
            
        except Exception as e:
            # 不能吞掉錯誤回空清單：app 會把「後端沒有的貼文」從本機移除，
            # 查詢失敗若被當成「一筆都沒有」，就會清空 app 的資料。
            self.logger.error(f"獲取已解析貼文失敗: {e}")
            raise
    
    # 不從 _processed_ids_cache 移除：軟刪除的貼文仍算「已處理」，抓取時要跳過
    _SOFT_DELETE_SQL = (
        "UPDATE posts SET deleted_at = COALESCE(deleted_at, CURRENT_TIMESTAMP), "
        "updated_at = CURRENT_TIMESTAMP WHERE post_id = ?"
    )

    def restore_post(self, post_id: str) -> bool:
        """還原已軟刪除的貼文（deleted_at = NULL）"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE posts SET deleted_at = NULL, updated_at = CURRENT_TIMESTAMP WHERE post_id = ?",
                (post_id,)
            )
            rows_affected = cursor.rowcount
            conn.commit()
            conn.close()
            if rows_affected > 0:
                self.logger.info(f"已還原貼文 {post_id}")
                return True
            self.logger.warning(f"找不到貼文 ID: {post_id}")
            return False
        except Exception as e:
            self.logger.error(f"還原貼文失敗: {e}")
            return False

    def get_manage_posts(self, post_id: Optional[str] = None) -> List[dict]:
        """管理網頁用：回傳所有貼文的完整欄位，包含沒有地址的與已軟刪除的。

        帶 post_id 時只回那一筆（找不到就是空清單）。
        """
        try:
            conn = sqlite3.connect(self.database_file)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute('''
                SELECT post_id, author, post_date, url, content,
                       parsed_store, parsed_address, parsed_category,
                       visited_at, latitude, longitude, created_at, updated_at, deleted_at
                FROM posts
                WHERE ? IS NULL OR post_id = ?
                ORDER BY created_at DESC, id DESC
            ''', (post_id, post_id))
            rows = [dict(row) for row in cursor.fetchall()]
            conn.close()
            return rows
        except Exception as e:
            self.logger.error(f"獲取管理清單失敗: {e}")
            raise

    def delete_post_by_id(self, post_id: str) -> bool:
        """根據 post_id 軟刪除貼文（寫入 deleted_at，資料列保留）

        已經刪除過的貼文再刪一次也算成功，且保留原本的刪除時間。
        """
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            cursor.execute(self._SOFT_DELETE_SQL, (post_id,))
            rows_affected = cursor.rowcount
            
            conn.commit()
            conn.close()
            
            if rows_affected > 0:
                self.logger.info(f"成功刪除貼文 {post_id}")
                return True
            else:
                self.logger.warning(f"找不到貼文 ID: {post_id}")
                return False
                
        except Exception as e:
            self.logger.error(f"刪除貼文失敗: {e}")
            return False
    
    def batch_delete_posts(self, post_ids: List[str]) -> dict:
        """批次刪除多個貼文
        
        Args:
            post_ids: 要刪除的貼文 ID 列表
            
        Returns:
            包含成功、失敗數量和詳細結果的字典
        """
        results = {
            "success_count": 0,
            "failed_count": 0,
            "success_posts": [],
            "failed_posts": []
        }
        
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            
            for post_id in post_ids:
                if not post_id:
                    results["failed_count"] += 1
                    results["failed_posts"].append({
                        "post_id": post_id,
                        "error": "post_id 為空"
                    })
                    continue
                
                try:
                    cursor.execute(self._SOFT_DELETE_SQL, (post_id,))
                    rows_affected = cursor.rowcount
                    
                    if rows_affected > 0:
                        results["success_count"] += 1
                        results["success_posts"].append(post_id)
                        
                        self.logger.info(f"成功刪除貼文 {post_id}")
                    else:
                        results["failed_count"] += 1
                        results["failed_posts"].append({
                            "post_id": post_id,
                            "error": "找不到該貼文 ID"
                        })
                        
                except Exception as e:
                    results["failed_count"] += 1
                    results["failed_posts"].append({
                        "post_id": post_id,
                        "error": str(e)
                    })
                    self.logger.error(f"刪除貼文 {post_id} 失敗: {e}")
            
            conn.commit()
            conn.close()
            
            self.logger.info(f"批次刪除完成: 成功 {results['success_count']} 篇，失敗 {results['failed_count']} 篇")
            return results
                
        except Exception as e:
            self.logger.error(f"批次刪除貼文失敗: {e}")
            return {
                "success_count": 0,
                "failed_count": len(post_ids),
                "success_posts": [],
                "failed_posts": [{"post_id": "批次操作", "error": str(e)}]
            }

    def update_visited_at(self, post_id: str, visited_at: Optional[str]) -> bool:
        """更新貼文的 visited_at 欄位（None 表示清除到訪記錄）"""
        try:
            conn = sqlite3.connect(self.database_file)
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE posts SET visited_at = ?, updated_at = CURRENT_TIMESTAMP WHERE post_id = ?",
                (visited_at, post_id)
            )
            rows_affected = cursor.rowcount
            conn.commit()
            conn.close()
            if rows_affected > 0:
                self.logger.info(f"已更新 visited_at: {post_id} -> {visited_at}")
                return True
            else:
                self.logger.warning(f"找不到貼文 ID: {post_id}")
                return False
        except Exception as e:
            self.logger.error(f"更新 visited_at 失敗: {e}")
            return False

    def find_duplicate_stores(self, name: str, latitude: float, longitude: float) -> List[dict]:
        """找出可能跟這間店重複的現有資料（不含已軟刪除的），同名的優先、再依距離排序"""
        conn = sqlite3.connect(self.database_file)
        try:
            conn.row_factory = sqlite3.Row
            rows = conn.execute('''
                SELECT post_id, parsed_store, parsed_address, parsed_category, latitude, longitude
                FROM posts
                WHERE deleted_at IS NULL
                  AND ((parsed_store IS NOT NULL AND parsed_store != '')
                       OR (latitude IS NOT NULL AND longitude IS NOT NULL))
            ''').fetchall()
        finally:
            conn.close()

        matches = []
        for row in map(dict, rows):
            reason = match_reason(name, latitude, longitude, row)
            if reason is None:
                continue
            has_coords = row["latitude"] is not None and row["longitude"] is not None
            row["distance_m"] = (
                round(distance_m(latitude, longitude, row["latitude"], row["longitude"]))
                if has_coords else None
            )
            row["reason"] = reason
            matches.append(row)
        # 同名的排最前面（App 會拿第一筆來問使用者），其餘依距離由近到遠
        matches.sort(key=lambda r: (r["reason"] != "same_name", r["distance_m"] is None, r["distance_m"] or 0))
        return matches

    def insert_manual_post(self, name: str, address: str, latitude: float, longitude: float,
                           category: str) -> str:
        """寫入一筆手動新增的店家，回傳產生的 post_id。

        店名與地址都直接填好，所以 /analyze（只挑店名空、地址 NULL 的）不會去動它；
        post_id 不會跟 IG shortcode 撞到，IG 抓取也不會碰到它。
        """
        post_id = f"manual-{uuid.uuid4()}"
        now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
        url = f"https://maps.apple.com/?ll={latitude},{longitude}&q={quote(name)}"
        content = f"手動新增\n{name}\n{address}"
        conn = sqlite3.connect(self.database_file)
        try:
            conn.execute('''
                INSERT INTO posts (post_id, author, post_date, post_type, url, content,
                                   parsed_store, parsed_address, parsed_category, latitude, longitude)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (post_id, "手動新增", now, "manual", url, content,
                  name, address, category, latitude, longitude))
            conn.commit()
        finally:
            conn.close()
        if self._processed_ids_cache is not None:
            self._processed_ids_cache.add(post_id)
        self.logger.info(f"已手動新增店家 {name}（{post_id}）")
        return post_id

    def get_parsed_post(self, post_id: str) -> Optional[dict]:
        """以 /posts/parsed 的格式回傳單一筆（找不到回 None）"""
        posts = self.get_parsed_posts(post_id=post_id)
        return posts[0] if posts else None

    def clear_cache(self):
        """清除快取"""
        self._processed_ids_cache = None
