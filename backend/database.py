"""
数据库模型 - SQLite
"""
import sqlite3
import json
import hashlib
import re
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any
from contextlib import contextmanager

from config import DB_PATH

# 视频扩展名：source_name 落库时去扩展名（弹窗「原文件」只展示文件名主体，
# 带 .mp4 对用户无意义；真正的原文件 path 另有字段，不受影响）。
# 只剥已知视频扩展名——避免把 `…S01E01.2160p` 这类无扩展名的尾部规格当后缀剥掉。
_MEDIA_EXT_RE = re.compile(
    r"\.(?:mp4|mkv|avi|ts|m2ts|mov|wmv|flv|iso|rmvb|webm|mpg|mpeg|strm)$", re.I)


def _strip_media_ext(name: Optional[str]) -> Optional[str]:
    if not name:
        return name
    m = _MEDIA_EXT_RE.search(name.strip())
    return name.strip()[:m.start()] if m else name.strip()


def file_fingerprint(file_name: str, file_size: Any) -> str:
    """计算文件指纹（MD5），用于去重记忆"""
    return hashlib.md5(f"{file_name}:{file_size}".encode("utf-8")).hexdigest()


def init_db():
    """初始化数据库"""
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS share_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                original_link TEXT NOT NULL,
                share_code TEXT,
                receive_code TEXT,
                file_name TEXT,
                file_size INTEGER,
                file_type TEXT,
                status TEXT DEFAULT 'pending',
                saved_file_id TEXT,
                saved_pickcode TEXT,
                my_share_code TEXT,
                my_share_link TEXT,
                my_receive_code TEXT,
                file_fp TEXT,
                file_sha TEXT,
                audit_status TEXT DEFAULT 'unknown',
                strm_path TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                notes TEXT
            )
        """)
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_type TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                progress INTEGER DEFAULT 0,
                total INTEGER DEFAULT 0,
                message TEXT,
                result TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 迁移：为旧表补充新增列
        for ddl in (
            "ALTER TABLE share_links ADD COLUMN my_receive_code TEXT",
            "ALTER TABLE share_links ADD COLUMN file_fp TEXT",
            "ALTER TABLE share_links ADD COLUMN file_sha TEXT",
            # 媒体库 TMDB 刮削字段
            "ALTER TABLE media_items ADD COLUMN poster_url TEXT",
            "ALTER TABLE media_items ADD COLUMN overview TEXT",
            "ALTER TABLE media_items ADD COLUMN rating REAL",
            "ALTER TABLE media_items ADD COLUMN tmdb_id TEXT",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass  # 列已存在

        # 回填：为旧记录计算文件指纹，保证去重记忆覆盖历史数据
        rows = conn.execute(
            "SELECT id, file_name, file_size FROM share_links WHERE file_fp IS NULL OR file_fp = ''"
        ).fetchall()
        for row in rows:
            fp = file_fingerprint(row["file_name"] or "", row["file_size"] or 0)
            conn.execute(
                "UPDATE share_links SET file_fp = ? WHERE id = ?", (fp, row["id"])
            )

        # 指纹索引，加速查重
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_share_links_fp ON share_links(file_fp)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_share_links_sha ON share_links(file_sha)")
        except sqlite3.OperationalError:
            pass

        # 媒体库表
        conn.execute("""
            CREATE TABLE IF NOT EXISTS media_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                original_name TEXT,
                year INTEGER,
                category TEXT DEFAULT 'movie',
                season INTEGER,
                episode INTEGER,
                source_link_id INTEGER,
                source_name TEXT,
                strm_path TEXT,
                strm_name TEXT,
                file_size INTEGER,
                in_library INTEGER DEFAULT 1,
                identify_source TEXT DEFAULT 'regex',
                version INTEGER DEFAULT 1,
                quality TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # 迁移：版本/画质列必须在建表之后补，否则新库建出来没有这两列
        for ddl in (
            "ALTER TABLE media_items ADD COLUMN version INTEGER DEFAULT 1",
            "ALTER TABLE media_items ADD COLUMN quality TEXT",
            # 单条媒体的播放来源覆盖：'' / 'auto' / 'original' / 'mine'
            # 空串或 auto = 跟随全局 settings.play_source
            "ALTER TABLE media_items ADD COLUMN play_source TEXT DEFAULT ''",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass  # 列已存在
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_name ON media_items(name)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_media_cat ON media_items(category)")
        except sqlite3.OperationalError:
            pass

        # WebDAV 外部连接表
        conn.execute("""
            CREATE TABLE IF NOT EXISTS webdav_connections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                username TEXT DEFAULT '',
                password TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # AI 助手会话与计划表（会话历史 + 两段式确认的计划单）
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT,
                intent TEXT,
                plan_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_chat_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                user_message TEXT,
                reply TEXT,
                intent TEXT,
                plan_json TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_msg_session ON ai_chat_messages(session_id, id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_plan_session ON ai_chat_plans(session_id, id)")
        except sqlite3.OperationalError:
            pass

        # 追剧日历：每条记录 = 一部作品的一季
        conn.execute("""
            CREATE TABLE IF NOT EXISTS drama_follows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tmdb_id TEXT,
                title TEXT NOT NULL,
                year INTEGER,
                season INTEGER DEFAULT 1,
                category TEXT DEFAULT 'tv',
                poster_url TEXT,
                overview TEXT,
                update_weekday INTEGER,
                update_time TEXT DEFAULT '20:00',
                total_episodes INTEGER,
                current_episode INTEGER DEFAULT 0,
                next_air_date TEXT,
                status TEXT DEFAULT 'active',
                next_check_at TEXT,
                last_check_at TEXT,
                last_result TEXT,
                last_found_episode INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_drama_status "
                         "ON drama_follows(status, next_check_at)")
        except sqlite3.OperationalError:
            pass

        # 播放历史：一条媒体条目一行（media_id 唯一），记录看到第几秒
        conn.execute("""
            CREATE TABLE IF NOT EXISTS play_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                media_id INTEGER NOT NULL UNIQUE,
                work_key TEXT,
                work_name TEXT,
                work_category TEXT,
                work_year INTEGER,
                tmdb_id TEXT,
                poster_url TEXT,
                season INTEGER,
                episode INTEGER,
                position_sec REAL DEFAULT 0,
                duration_sec REAL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_play_work "
                         "ON play_history(work_key, updated_at)")
        except sqlite3.OperationalError:
            pass


@contextmanager
def get_db():
    """获取数据库连接"""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


class ShareLinkModel:
    """分享链接数据模型"""
    
    @staticmethod
    def create(
        original_link: str,
        share_code: Optional[str] = None,
        receive_code: Optional[str] = None,
        file_name: Optional[str] = None,
        file_size: Optional[int] = None,
        file_type: Optional[str] = None,
        file_fp: Optional[str] = None,
        file_sha: Optional[str] = None,
        notes: Optional[str] = None
    ) -> int:
        """创建分享链接记录"""
        with get_db() as conn:
            cursor = conn.execute("""
                INSERT INTO share_links
                (original_link, share_code, receive_code, file_name, file_size, file_type, file_fp, file_sha, notes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (original_link, share_code, receive_code, file_name, file_size, file_type, file_fp, file_sha, notes))
            return cursor.lastrowid

    @staticmethod
    def find_history(file_fp: str, file_sha: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """按文件指纹/SHA1 查找历史处理记录（去重记忆）

        :param file_fp: md5 指纹（文件名:文件大小）
        :param file_sha: 115 返回的文件 SHA1
        :return: 最近一条匹配记录，无匹配返回 None
        """
        with get_db() as conn:
            if file_sha:
                row = conn.execute(
                    """
                    SELECT * FROM share_links
                    WHERE file_fp = ? OR file_sha = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (file_fp, file_sha)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM share_links WHERE file_fp = ? ORDER BY id DESC LIMIT 1",
                    (file_fp,)
                ).fetchone()
            return dict(row) if row else None
    
    @staticmethod
    def find_by_file(file_name: str, file_sha: Optional[str] = None,
                     notes_prefix: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """按文件名(+SHA1)找已有记录。整理重跑时用来做幂等，避免插重复行。

        :param notes_prefix: notes 前缀过滤（如 '整理分享自动生成'）
        :return: 最近一条匹配记录，无匹配返回 None
        """
        sql = "SELECT * FROM share_links WHERE file_name = ?"
        args: List[Any] = [file_name]
        if file_sha:
            sql += " AND file_sha = ?"
            args.append(file_sha)
        if notes_prefix:
            sql += " AND notes LIKE ?"
            args.append(notes_prefix + "%")
        sql += " ORDER BY id DESC LIMIT 1"
        with get_db() as conn:
            row = conn.execute(sql, args).fetchone()
            return dict(row) if row else None

    @staticmethod
    def update(
        id: int,
        status: Optional[str] = None,
        file_name: Optional[str] = None,
        saved_file_id: Optional[str] = None,
        saved_pickcode: Optional[str] = None,
        my_share_code: Optional[str] = None,
        my_share_link: Optional[str] = None,
        my_receive_code: Optional[str] = None,
        audit_status: Optional[str] = None,
        strm_path: Optional[str] = None,
        notes: Optional[str] = None
    ):
        """更新分享链接记录"""
        updates = []
        values = []

        if status is not None:
            updates.append("status = ?")
            values.append(status)
        if file_name is not None:
            updates.append("file_name = ?")
            values.append(file_name)
        if saved_file_id is not None:
            updates.append("saved_file_id = ?")
            values.append(saved_file_id)
        if saved_pickcode is not None:
            updates.append("saved_pickcode = ?")
            values.append(saved_pickcode)
        if my_share_code is not None:
            updates.append("my_share_code = ?")
            values.append(my_share_code)
        if my_share_link is not None:
            updates.append("my_share_link = ?")
            values.append(my_share_link)
        if my_receive_code is not None:
            updates.append("my_receive_code = ?")
            values.append(my_receive_code)
        if audit_status is not None:
            updates.append("audit_status = ?")
            values.append(audit_status)
        if strm_path is not None:
            updates.append("strm_path = ?")
            values.append(strm_path)
        if notes is not None:
            updates.append("notes = ?")
            values.append(notes)
        
        if updates:
            updates.append("updated_at = CURRENT_TIMESTAMP")
            values.append(id)
            
            with get_db() as conn:
                conn.execute(f"""
                    UPDATE share_links 
                    SET {', '.join(updates)}
                    WHERE id = ?
                """, values)
    
    @staticmethod
    def get(id: int) -> Optional[Dict[str, Any]]:
        """获取单个记录"""
        with get_db() as conn:
            row = conn.execute("SELECT * FROM share_links WHERE id = ?", (id,)).fetchone()
            return dict(row) if row else None
    
    @staticmethod
    def list_all(status: Optional[str] = None, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        """获取所有记录"""
        with get_db() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM share_links WHERE status = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (status, limit, offset)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM share_links ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (limit, offset)
                ).fetchall()
            return [dict(row) for row in rows]
    
    @staticmethod
    def count(status: Optional[str] = None) -> int:
        """统计记录数"""
        with get_db() as conn:
            if status:
                row = conn.execute(
                    "SELECT COUNT(*) as count FROM share_links WHERE status = ?",
                    (status,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) as count FROM share_links").fetchone()
            return row['count']
    
    @staticmethod
    def delete(id: int):
        """删除记录"""
        with get_db() as conn:
            conn.execute("DELETE FROM share_links WHERE id = ?", (id,))
    
    @staticmethod
    def get_pending_audit() -> List[Dict[str, Any]]:
        """获取待审核的记录（流程结束后状态为 shared/completed，不能只查 saved）"""
        with get_db() as conn:
            rows = conn.execute("""
                SELECT * FROM share_links
                WHERE my_share_code IS NOT NULL
                  AND audit_status IN ('unknown', 'pending')
                  AND status NOT IN ('canceled', 'failed')
                ORDER BY created_at ASC
            """).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def get_by_my_share_code(my_share_code: str) -> List[Dict[str, Any]]:
        """按我方分享码取所有行（整目录分享时多集共用同一个 my_share_code）。"""
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM share_links WHERE my_share_code = ? ORDER BY id ASC",
                (my_share_code,)
            ).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def get_by_source_share(share_code: str,
                            notes_prefix: Optional[str] = None) -> List[Dict[str, Any]]:
        """按「来源分享码」查历史记录。

        盘搜自动监控用它判断某个盘搜分享是否已处理过（避免反复请求 115）。
        注意区分 share_code（来源分享）和 my_share_code（我方生成的分享）。
        """
        sql = "SELECT * FROM share_links WHERE share_code = ?"
        args: List[Any] = [share_code]
        if notes_prefix:
            sql += " AND notes LIKE ?"
            args.append(notes_prefix + "%")
        sql += " ORDER BY id ASC"
        with get_db() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    @staticmethod
    def get_share_codes_by_notes_prefix(notes_prefix: str) -> set:
        """按 notes 前缀取出所有分享码（整理产出的分享用它做保护白名单）。"""
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT my_share_code FROM share_links "
                "WHERE notes LIKE ? AND my_share_code IS NOT NULL AND my_share_code <> ''",
                (notes_prefix + "%",)
            ).fetchall()
            return {r[0] for r in rows}

    @staticmethod
    def get_share_codes_by_source(notes_prefix: str) -> set:
        """按 notes 前缀取出所有**来源**分享码（share_code 列）。

        盘搜自动监控用它整批判断「哪些盘搜候选已经处理过」。必须在截断候选
        之前过滤：只靠 process_pansou_share 里逐条查，最新 N 条全被处理过时
        后面没处理过的老候选永远轮不到（实测 2026-12-02 卡了 9 小时）。
        """
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT share_code FROM share_links "
                "WHERE notes LIKE ? AND share_code IS NOT NULL AND share_code <> ''",
                (notes_prefix + "%",)
            ).fetchall()
            return {r[0] for r in rows}

    @staticmethod
    def get_share_codes_with_saved_file() -> set:
        """取出「文件仍在自己网盘里」的记录的 my_share_code。

        这类分享取消后播放链路要多绕一层兜底，且通常是用户正在用的正片链接，
        因此加入违规清理的保护白名单。
        """
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT my_share_code FROM share_links "
                "WHERE saved_file_id IS NOT NULL AND saved_file_id <> '' "
                "AND my_share_code IS NOT NULL AND my_share_code <> ''"
            ).fetchall()
            return {r[0] for r in rows}

    @staticmethod
    def get_all_registered_share_codes() -> set:
        """取出库里登记过的所有 my_share_code（不限 saved_file_id）。

        只要用户还有一条记录指向这个分享，就说明这是「在用」的链接，
        自动清理不该动它——取消后播放会立刻断链。
        """
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT my_share_code FROM share_links "
                "WHERE my_share_code IS NOT NULL AND my_share_code <> ''"
            ).fetchall()
            return {r[0] for r in rows}


class TaskModel:
    """任务模型"""
    
    @staticmethod
    def create(task_type: str, total: int = 0) -> int:
        """创建任务"""
        with get_db() as conn:
            cursor = conn.execute("""
                INSERT INTO tasks (task_type, total) VALUES (?, ?)
            """, (task_type, total))
            return cursor.lastrowid
    
    @staticmethod
    def update(
        id: int,
        status: Optional[str] = None,
        progress: Optional[int] = None,
        total: Optional[int] = None,
        message: Optional[str] = None,
        result: Optional[str] = None
    ):
        """更新任务"""
        updates = []
        values = []
        
        if status is not None:
            updates.append("status = ?")
            values.append(status)
        if progress is not None:
            updates.append("progress = ?")
            values.append(progress)
        if total is not None:
            updates.append("total = ?")
            values.append(total)
        if message is not None:
            updates.append("message = ?")
            values.append(message)
        if result is not None:
            updates.append("result = ?")
            values.append(result)
        
        if updates:
            updates.append("updated_at = CURRENT_TIMESTAMP")
            values.append(id)
            
            with get_db() as conn:
                conn.execute(f"""
                    UPDATE tasks 
                    SET {', '.join(updates)}
                    WHERE id = ?
                """, values)
    
    @staticmethod
    def get(id: int) -> Optional[Dict[str, Any]]:
        """获取任务"""
        with get_db() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (id,)).fetchone()
            return dict(row) if row else None
    
    @staticmethod
    def get_running() -> List[Dict[str, Any]]:
        """获取运行中的任务"""
        with get_db() as conn:
            rows = conn.execute("""
                SELECT * FROM tasks 
                WHERE status IN ('running', 'pending')
                ORDER BY created_at ASC
            """).fetchall()
            return [dict(row) for row in rows]


class SettingsModel:
    """设置模型"""
    
    @staticmethod
    def get(key: str, default: Optional[str] = None) -> Optional[str]:
        """获取设置"""
        with get_db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row['value'] if row else default
    
    @staticmethod
    def set(key: str, value: str):
        """设置值"""
        with get_db() as conn:
            conn.execute("""
                INSERT OR REPLACE INTO settings (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
            """, (key, value))


class MediaModel:
    """媒体库模型"""

    @staticmethod
    def upsert(name: str, category: str, year: Optional[int] = None,
               season: Optional[int] = None, episode: Optional[int] = None,
               source_link_id: Optional[int] = None, source_name: Optional[str] = None,
               strm_path: Optional[str] = None, strm_name: Optional[str] = None,
               file_size: Optional[int] = None, identify_source: str = "regex",
               poster_url: Optional[str] = None, overview: Optional[str] = None,
               rating: Optional[float] = None, tmdb_id: Optional[str] = None,
               version: int = 1, quality: str = "") -> int:
        """按 (name, season, episode, category, version) 去重入库；已存在则更新。

        poster_url/overview/rating/tmdb_id 为 None 时不触碰（保留旧值）；
        UPDATE 分支仅在值非空时写入，避免刮削失败的空串覆盖掉已有封面。

        version 用于区分同一部作品的多个版本（同一集的 4K / 1080p 各存一条）。
        """
        with get_db() as conn:
            row = conn.execute(
                "SELECT id FROM media_items WHERE name=? AND category=? AND IFNULL(season,0)=IFNULL(?,0) "
                "AND IFNULL(episode,0)=IFNULL(?,0) AND IFNULL(version,1)=?",
                (name, category, season, episode, int(version or 1)),
            ).fetchone()
            if not row:
                # 分类被重新判定过（movie→anime 之类）时，同一条作品会因 category 不同
                # 落到「精确匹配」之外 → 变成两条重复记录。
                # 这里放宽到 (name, season, episode, version)，把旧行的 category 更新掉。
                row = conn.execute(
                    "SELECT id FROM media_items WHERE name=? AND IFNULL(season,0)=IFNULL(?,0) "
                    "AND IFNULL(episode,0)=IFNULL(?,0) AND IFNULL(version,1)=? "
                    "ORDER BY id LIMIT 1",
                    (name, season, episode, int(version or 1)),
                ).fetchone()
                if row:
                    conn.execute("UPDATE media_items SET category=? WHERE id=?",
                                 (category, row["id"]))
            if row:
                sets = ["original_name=IFNULL(?, original_name)", "year=IFNULL(?, year)",
                        "source_link_id=IFNULL(?, source_link_id)",
                        "source_name=IFNULL(?, source_name)", "strm_path=IFNULL(?, strm_path)",
                        "strm_name=IFNULL(?, strm_name)", "file_size=IFNULL(?, file_size)",
                        "identify_source=?", "in_library=1", "updated_at=CURRENT_TIMESTAMP"]
                vals = [_strip_media_ext(source_name), year, source_link_id,
                        _strip_media_ext(source_name), strm_path,
                        strm_name, file_size, identify_source]
                if poster_url:
                    sets.append("poster_url=?"); vals.append(poster_url)
                if overview:
                    sets.append("overview=?"); vals.append(overview)
                if rating:
                    sets.append("rating=?"); vals.append(rating)
                if tmdb_id:
                    sets.append("tmdb_id=?"); vals.append(tmdb_id)
                if quality:
                    sets.append("quality=?"); vals.append(quality)
                vals.append(row["id"])
                conn.execute(f"UPDATE media_items SET {', '.join(sets)} WHERE id=?", vals)
                return row["id"]
            cur = conn.execute("""
                INSERT INTO media_items
                (name, original_name, year, category, season, episode, source_link_id,
                 source_name, strm_path, strm_name, file_size, identify_source,
                 poster_url, overview, rating, tmdb_id, version, quality)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (name, _strip_media_ext(source_name), year, category, season, episode,
                  source_link_id, _strip_media_ext(source_name), strm_path, strm_name,
                  file_size, identify_source,
                  poster_url or "", overview or "", rating or 0, tmdb_id or "",
                  int(version or 1), quality or ""))
            return cur.lastrowid

    @staticmethod
    def get(id: int) -> Optional[Dict[str, Any]]:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM media_items WHERE id=?", (id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def find_by_source_link(link_id: int) -> Optional[Dict[str, Any]]:
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM media_items WHERE source_link_id=? ORDER BY id DESC LIMIT 1",
                (link_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def list_all(category: Optional[str] = None, keyword: Optional[str] = None,
                 limit: int = 500, offset: int = 0) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM media_items WHERE 1=1"
        params: List[Any] = []
        if category:
            sql += " AND category=?"
            params.append(category)
        if keyword:
            sql += " AND (name LIKE ? OR IFNULL(original_name,'') LIKE ?)"
            params += [f"%{keyword}%", f"%{keyword}%"]
        sql += " ORDER BY name ASC LIMIT ? OFFSET ?"
        params += [limit, offset]
        with get_db() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    @staticmethod
    def list_distinct_names(category: Optional[str] = None,
                            limit: int = 5000) -> List[Dict[str, Any]]:
        """去重作品名清单（媒体库搜索无结果时的相近推荐用）。

        返回 name/category/tmdb_id/year/poster_url 以及该名字的入库行数与最大 id
        （同名的多行视为同一作品，取任意一行为代表）。
        """
        sql = ("SELECT name, category, tmdb_id, year, poster_url, "
               "COUNT(*) AS episode_rows, MAX(id) AS max_id "
               "FROM media_items WHERE IFNULL(name,'') <> ''")
        params: List[Any] = []
        if category:
            sql += " AND category=?"
            params.append(category)
        sql += " GROUP BY name LIMIT ?"
        params.append(limit)
        with get_db() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    @staticmethod
    def count(category: Optional[str] = None) -> int:
        """条目数（一集/一个源算一条）。统计面板请用 count_works。"""
        with get_db() as conn:
            if category:
                row = conn.execute("SELECT COUNT(*) c FROM media_items WHERE category=?", (category,)).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) c FROM media_items").fetchone()
            return row["c"]

    # 作品聚合键（与前端 groupedMedia 保持一致）：
    #   分集型分类按 tmdb_id（缺省剧名）聚成一部作品；
    #   电影按 tmdb_id（缺省剧名+年份）聚合，多源算一部。
    _WORK_KEY_SQL = (
        "CASE WHEN category IN ('tv','variety','anime','cartoon','doc') "
        "THEN 'ep-' || IFNULL(NULLIF(tmdb_id,''), 'name:' || IFNULL(name,'')) "
        "ELSE 'mv-' || IFNULL(NULLIF(tmdb_id,''), 'name:' || IFNULL(name,'') || "
        "CASE WHEN IFNULL(year,0) <> 0 THEN '|' || CAST(year AS TEXT) ELSE '' END) END"
    )

    @staticmethod
    def count_works(category: Optional[str] = None) -> int:
        """作品数（一部剧算一条，不管多少集；电影多个源算一条）。"""
        with get_db() as conn:
            sql = f"SELECT COUNT(DISTINCT {MediaModel._WORK_KEY_SQL}) c FROM media_items"
            params: List[Any] = []
            if category:
                sql += " WHERE category=?"
                params.append(category)
            return conn.execute(sql, params).fetchone()["c"]

    @staticmethod
    def count_episodes(category: Optional[str] = None) -> int:
        """集数（分集作品的实际集数；电影按源数算）。"""
        with get_db() as conn:
            sql = ("SELECT COUNT(*) c FROM media_items "
                   "WHERE IFNULL(episode,0) > 0")
            params: List[Any] = []
            if category:
                sql += " AND category=?"
                params.append(category)
            return conn.execute(sql, params).fetchone()["c"]

    @staticmethod
    def update(id: int, name: Optional[str] = None, year: Optional[int] = None,
               category: Optional[str] = None, season: Optional[int] = None,
               episode: Optional[int] = None, strm_path: Optional[str] = None,
               strm_name: Optional[str] = None, identify_source: Optional[str] = None,
               in_library: Optional[int] = None,
               poster_url: Optional[str] = None, overview: Optional[str] = None,
               rating: Optional[float] = None, tmdb_id: Optional[str] = None,
               original_name: Optional[str] = None, file_size: Optional[int] = None,
               source_name: Optional[str] = None, quality: Optional[str] = None,
               play_source: Optional[str] = None):
        updates, values = [], []
        for col, val in (("name", name), ("year", year), ("category", category),
                         ("season", season), ("episode", episode), ("strm_path", strm_path),
                         ("strm_name", strm_name), ("identify_source", identify_source),
                         ("in_library", in_library),
                         ("poster_url", poster_url), ("overview", overview),
                         ("rating", rating), ("tmdb_id", tmdb_id),
                         ("original_name", original_name), ("file_size", file_size),
                         ("source_name", _strip_media_ext(source_name)),
                         ("quality", quality), ("play_source", play_source)):
            if val is not None:
                updates.append(f"{col}=?")
                values.append(val)
        if updates:
            updates.append("updated_at=CURRENT_TIMESTAMP")
            values.append(id)
            with get_db() as conn:
                conn.execute(f"UPDATE media_items SET {', '.join(updates)} WHERE id=?", values)

    @staticmethod
    def list_by_work(name: Optional[str] = None, tmdb_id: Optional[str] = None,
                     category: Optional[str] = None) -> List[Dict[str, Any]]:
        """按作品查出该作品已入库的所有条目（用于「补缺集」与「版本替换」比对）。

        传 tmdb_id 优先（最可靠）；否则按 name 精确匹配。
        返回按 season/episode/version 排序的记录列表。
        """
        sql = "SELECT * FROM media_items WHERE 1=1"
        params: List[Any] = []
        if tmdb_id:
            sql += " AND tmdb_id=?"
            params.append(tmdb_id)
        elif name:
            sql += " AND name=?"
            params.append(name)
        else:
            return []
        if category:
            sql += " AND category=?"
            params.append(category)
        sql += (" ORDER BY IFNULL(season,0) ASC, IFNULL(episode,0) ASC,"
                " IFNULL(version,1) ASC, file_size DESC")
        with get_db() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    @staticmethod
    def list_by_work_key(work_key: str) -> List[Dict[str, Any]]:
        """按作品聚合键查该作品全部条目（供播放历史点封面拉分集列表）。"""
        if not work_key:
            return []
        sql = (f"SELECT * FROM media_items WHERE ({MediaModel._WORK_KEY_SQL}) = ?"
               " ORDER BY IFNULL(season,0) ASC, IFNULL(episode,0) ASC,"
               " IFNULL(version,1) ASC, file_size DESC")
        with get_db() as conn:
            return [dict(r) for r in conn.execute(sql, (work_key,)).fetchall()]

    @staticmethod
    def delete(id: int):
        with get_db() as conn:
            conn.execute("DELETE FROM media_items WHERE id=?", (id,))


class PlayHistoryModel:
    """播放历史：一条媒体条目一行，记录看到第几秒。"""

    @staticmethod
    def get_by_media(media_id: int) -> Optional[Dict[str, Any]]:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM play_history WHERE media_id=?",
                               (media_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def list_recent(limit: int = 500) -> List[Dict[str, Any]]:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM play_history ORDER BY updated_at DESC, id DESC LIMIT ?",
                (limit,)).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def upsert(media_id: int, work_key: str, work_name: str = "",
               work_category: str = "", work_year: Optional[int] = None,
               tmdb_id: str = "", poster_url: str = "",
               season: Optional[int] = None, episode: Optional[int] = None,
               position_sec: float = 0, duration_sec: float = 0):
        with get_db() as conn:
            exists = conn.execute(
                "SELECT id FROM play_history WHERE media_id=?", (media_id,)).fetchone()
            if exists:
                # ⚠️ CURRENT_TIMESTAMP 是 UTC，会差 8 小时；历史页直接展示时间，用本地时间
                conn.execute(
                    "UPDATE play_history SET work_key=?, work_name=?, work_category=?,"
                    " work_year=?, tmdb_id=?, poster_url=?, season=?, episode=?,"
                    " position_sec=?, duration_sec=?, updated_at=datetime('now','localtime')"
                    " WHERE media_id=?",
                    (work_key, work_name, work_category, work_year, tmdb_id,
                     poster_url, season, episode, position_sec, duration_sec, media_id))
            else:
                conn.execute(
                    "INSERT INTO play_history (media_id, work_key, work_name,"
                    " work_category, work_year, tmdb_id, poster_url, season, episode,"
                    " position_sec, duration_sec, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now','localtime'))",
                    (media_id, work_key, work_name, work_category, work_year,
                     tmdb_id, poster_url, season, episode, position_sec, duration_sec))

    @staticmethod
    def delete_by_media(media_id: int):
        with get_db() as conn:
            conn.execute("DELETE FROM play_history WHERE media_id=?", (media_id,))

    @staticmethod
    def delete_by_work(work_key: str):
        with get_db() as conn:
            conn.execute("DELETE FROM play_history WHERE work_key=?", (work_key,))

    @staticmethod
    def clear_all():
        with get_db() as conn:
            conn.execute("DELETE FROM play_history")


class DramaModel:
    """追剧日历：每条记录 = 一部作品的一季。"""

    # 允许更新的列白名单（其余字段一律忽略）
    _UPDATABLE = (
        "tmdb_id", "title", "year", "season", "category", "poster_url", "overview",
        "update_weekday", "update_time", "total_episodes", "current_episode",
        "next_air_date", "status", "next_check_at", "last_check_at",
        "last_result", "last_found_episode",
    )

    @staticmethod
    def create(tmdb_id: Optional[str] = None, title: str = "",
               year: Optional[int] = None, season: int = 1,
               category: str = "tv", poster_url: Optional[str] = None,
               overview: Optional[str] = None,
               update_weekday: Optional[int] = None, update_time: str = "20:00",
               total_episodes: Optional[int] = None,
               next_air_date: Optional[str] = None, status: str = "active",
               next_check_at: Optional[str] = None) -> int:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO drama_follows (tmdb_id, title, year, season, category,"
                " poster_url, overview, update_weekday, update_time, total_episodes,"
                " next_air_date, status, next_check_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tmdb_id or None, title, year, season, category, poster_url or None,
                 overview or None, update_weekday, update_time or "20:00",
                 total_episodes, next_air_date or None, status, next_check_at))
            return cur.lastrowid

    @staticmethod
    def get(id: int) -> Optional[Dict[str, Any]]:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM drama_follows WHERE id=?", (id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def list_all(status: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM drama_follows"
        args: List[Any] = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY id DESC"
        with get_db() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    @staticmethod
    def list_due(now_text: str) -> List[Dict[str, Any]]:
        """到点该检查的追剧（next_check_at 为空视为立即到期）。"""
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM drama_follows WHERE status='active' "
                "AND (next_check_at IS NULL OR next_check_at = '' OR next_check_at <= ?) "
                "ORDER BY IFNULL(next_check_at,'') ASC, id ASC", (now_text,)).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def find_by_title(title: str) -> Optional[Dict[str, Any]]:
        t = (title or "").strip()
        if not t:
            return None
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM drama_follows WHERE title=? ORDER BY id DESC LIMIT 1",
                (t,)).fetchone()
            if row:
                return dict(row)
            rows = conn.execute("SELECT * FROM drama_follows ORDER BY id DESC").fetchall()
        for r in rows:
            rt = (r["title"] or "").strip()
            if rt and (rt in t or t in rt):
                return dict(r)
        return None

    @staticmethod
    def update(id: int, **fields) -> None:
        # 显式传入 None = 把该列清空（如 TMDB 不再有后续集时要清 next_air_date），
        # 只有「没传这个 key」才表示不改。
        updates, values = [], []
        for col in DramaModel._UPDATABLE:
            if col in fields:
                updates.append(f"{col}=?")
                values.append(fields[col])
        if not updates:
            return
        updates.append("updated_at=CURRENT_TIMESTAMP")
        values.append(id)
        with get_db() as conn:
            conn.execute(f"UPDATE drama_follows SET {', '.join(updates)} WHERE id=?", values)

    @staticmethod
    def delete(id: int) -> None:
        with get_db() as conn:
            conn.execute("DELETE FROM drama_follows WHERE id=?", (id,))


class WebDAVConnectionModel:
    """外部 WebDAV 连接"""

    @staticmethod
    def list_all() -> List[Dict[str, Any]]:
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM webdav_connections ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def get(id: int) -> Optional[Dict[str, Any]]:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM webdav_connections WHERE id=?", (id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def create(name: str, url: str, username: str = "", password: str = "") -> int:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO webdav_connections (name,url,username,password) VALUES (?,?,?,?)",
                (name, url, username, password))
            return cur.lastrowid

    @staticmethod
    def update(id: int, name: Optional[str] = None, url: Optional[str] = None,
               username: Optional[str] = None, password: Optional[str] = None):
        updates, values = [], []
        for col, val in (("name", name), ("url", url), ("username", username), ("password", password)):
            if val is not None:
                updates.append(f"{col}=?")
                values.append(val)
        if updates:
            values.append(id)
            with get_db() as conn:
                conn.execute(f"UPDATE webdav_connections SET {', '.join(updates)} WHERE id=?", values)

    @staticmethod
    def delete(id: int):
        with get_db() as conn:
            conn.execute("DELETE FROM webdav_connections WHERE id=?", (id,))


class AiChatMessageModel:
    """AI 助手会话消息（一条 user 或一条 assistant）。"""

    @staticmethod
    def create(session_id: str, role: str, content: str,
               intent: Optional[str] = None, plan_id: Optional[int] = None) -> int:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO ai_chat_messages (session_id, role, content, intent, plan_id) "
                "VALUES (?,?,?,?,?)",
                (session_id, role, content or "", intent, plan_id))
            return cur.lastrowid

    @staticmethod
    def list_by_session(session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """取该会话最近的消息（按 id 正序）。"""
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM ai_chat_messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
                (session_id, limit)).fetchall()
            return [dict(r) for r in reversed(rows)]

    @staticmethod
    def clear_session(session_id: str):
        with get_db() as conn:
            conn.execute("DELETE FROM ai_chat_messages WHERE session_id=?", (session_id,))


class AiChatPlanModel:
    """AI 助手的待确认计划（破坏性操作两段式）。"""

    @staticmethod
    def create(session_id: str, user_message: str, reply: str,
               intent: str, plan_json: str) -> int:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO ai_chat_plans (session_id, user_message, reply, intent, plan_json) "
                "VALUES (?,?,?,?,?)",
                (session_id, user_message or "", reply or "", intent, plan_json))
            return cur.lastrowid

    @staticmethod
    def get(id: int) -> Optional[Dict[str, Any]]:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM ai_chat_plans WHERE id=?", (id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def get_pending(session_id: str) -> Optional[Dict[str, Any]]:
        """该会话最新的待确认计划（同一会话只保留一个待确认）。"""
        with get_db() as conn:
            row = conn.execute(
                "SELECT * FROM ai_chat_plans WHERE session_id=? AND status='pending' "
                "ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
            return dict(row) if row else None

    @staticmethod
    def list_by_session(session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM ai_chat_plans WHERE session_id=? ORDER BY id DESC LIMIT ?",
                (session_id, limit)).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def update_status(id: int, status: str, reply: Optional[str] = None):
        updates = ["status=?", "updated_at=CURRENT_TIMESTAMP"]
        values: List[Any] = [status]
        if reply is not None:
            updates.insert(1, "reply=?")
            values.append(reply)
        values.append(id)
        with get_db() as conn:
            conn.execute(f"UPDATE ai_chat_plans SET {', '.join(updates)} WHERE id=?", values)

    @staticmethod
    def reject_pending(session_id: str) -> int:
        """把该会话所有待确认计划标为已取消（新建计划时调用，保证只有一个 pending）。"""
        with get_db() as conn:
            cur = conn.execute(
                "UPDATE ai_chat_plans SET status='rejected', updated_at=CURRENT_TIMESTAMP "
                "WHERE session_id=? AND status='pending'", (session_id,))
            return cur.rowcount

    @staticmethod
    def clear_session(session_id: str):
        with get_db() as conn:
            conn.execute("DELETE FROM ai_chat_plans WHERE session_id=?", (session_id,))

