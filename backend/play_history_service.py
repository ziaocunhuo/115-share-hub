"""播放历史与断点续播。

一条媒体条目（media_items.id）对应一条历史记录，记录看到第几秒。
历史页按「作品聚合键 work_key」合并成一张封面（同一部剧的所有集算一部），
与前端 groupedMedia / MediaModel._WORK_KEY_SQL 使用同一套聚合键。
"""
import logging
from typing import Any, Dict, List, Optional

from database import MediaModel, PlayHistoryModel

logger = logging.getLogger(__name__)

# 分集型分类（与 category_rules.EPISODE_CATEGORIES / 前端 EPISODE_CATS 一致）
EPISODE_CATEGORIES = {"tv", "variety", "anime", "cartoon", "doc"}


def compute_work_key(m: Dict[str, Any]) -> str:
    """Python 版 MediaModel._WORK_KEY_SQL，必须与 SQL 逐字等价。

    分集分类：'ep-' + (tmdb_id or 'name:' + name)
    其他（电影）：'mv-' + (tmdb_id or 'name:' + name + ('|year' if year))
    注意年份只挂在「无 tmdb_id 的名称兜底」分支上（IFNULL 的第二个参数整体）。
    """
    cat = (m.get("category") or "").lower()
    tmdb_id = m.get("tmdb_id") or ""
    if tmdb_id:
        base = tmdb_id
    else:
        base = "name:" + (m.get("name") or "")
        if cat not in EPISODE_CATEGORIES:
            year = m.get("year") or 0
            if year:
                base += "|" + str(year)
    return ("ep-" if cat in EPISODE_CATEGORIES else "mv-") + base


def record(media_id: int, position: float, duration: float) -> Dict[str, Any]:
    """记录/更新一条播放进度。媒体不存在时返回 success=False。"""
    m = MediaModel.get(media_id)
    if not m:
        return {"success": False, "message": "媒体条目不存在"}
    position = max(0.0, float(position or 0))
    duration = max(0.0, float(duration or 0))
    if duration and position > duration:
        position = duration
    PlayHistoryModel.upsert(
        media_id=media_id,
        work_key=compute_work_key(m),
        work_name=m.get("name") or "",
        work_category=m.get("category") or "",
        work_year=m.get("year"),
        tmdb_id=m.get("tmdb_id") or "",
        poster_url=m.get("poster_url") or "",
        season=m.get("season"),
        episode=m.get("episode"),
        position_sec=position,
        duration_sec=duration,
    )
    return {"success": True, "data": {
        "media_id": media_id, "position_sec": position, "duration_sec": duration}}


def list_grouped(limit: int = 60) -> List[Dict[str, Any]]:
    """历史清单：按 work_key 合并，每组取最近播放的一行做代表。"""
    rows = PlayHistoryModel.list_recent(limit=max(limit * 20, 500))
    groups: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for r in rows:
        key = r.get("work_key") or ("media:" + str(r.get("media_id")))
        g = groups.get(key)
        if not g:
            duration = float(r.get("duration_sec") or 0)
            position = float(r.get("position_sec") or 0)
            pct = round(position / duration * 100, 1) if duration > 0 else 0
            pct = max(0.0, min(100.0, pct))
            g = {
                "work_key": key,
                "name": r.get("work_name") or "",
                "category": r.get("work_category") or "movie",
                "year": r.get("work_year"),
                "tmdb_id": r.get("tmdb_id") or "",
                "poster_url": r.get("poster_url") or "",
                "is_tv": (r.get("work_category") or "").lower() in EPISODE_CATEGORIES,
                "media_id": r.get("media_id"),
                "season": r.get("season"),
                "episode": r.get("episode"),
                "position_sec": position,
                "duration_sec": duration,
                "progress_pct": pct,
                "last_played_at": r.get("updated_at") or "",
                "episode_rows": [],
            }
            groups[key] = g
            order.append(key)
        # rows 已按 updated_at DESC，首行即代表行；其余只补 episode_rows
        g["episode_rows"].append({
            "media_id": r.get("media_id"),
            "season": r.get("season"),
            "episode": r.get("episode"),
            "position_sec": float(r.get("position_sec") or 0),
            "duration_sec": float(r.get("duration_sec") or 0),
        })
    out = []
    for key in order[:limit]:
        g = groups[key]
        g["episode_count"] = len(g["episode_rows"])
        # 历史里出现过的季数（>1 时前端集号要带季前缀，否则跨季同集号会混）
        g["season_count"] = len({int(r.get("season") or 1) for r in g["episode_rows"]})
        out.append(g)
    return out


def delete_work(work_key: str) -> Dict[str, Any]:
    PlayHistoryModel.delete_by_work(work_key)
    return {"success": True}


def delete_entry(media_id: int) -> Dict[str, Any]:
    PlayHistoryModel.delete_by_media(media_id)
    return {"success": True}


def clear_all() -> Dict[str, Any]:
    PlayHistoryModel.clear_all()
    return {"success": True}
