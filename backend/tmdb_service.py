"""
TMDB 识别与刮削服务（参考影搜 jysearch / CloudMediaHub 实现）。

- 配置存 settings 表：tmdb_api_key / tmdb_proxy / tmdb_language / tmdb_enabled
- /search/multi 搜标题 → 打分选最佳匹配 → /movie|tv/{id} 取详情
- 海报：https://image.tmdb.org/t/p/w500{poster_path}
- 国内访问 TMDB 通常需要代理，tmdb_proxy 支持 http(s):// 和 socks5://
"""
import re
import logging
from typing import Dict, Any, List, Optional

import httpx

from database import SettingsModel

logger = logging.getLogger(__name__)

TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"

# 标题里的噪音词（用于 TMDB 匹配前清洗）
_MATCH_NOISE = re.compile(
    r"[\.\s_\-\[](?:4K|2160p|1080p|720p|BluRay|WEB-?DL|HDTV|DVDRip|REMUX|H\.?26[45]|HEVC|"
    r"x26[45]|AAC|FLAC|DTS(?:-HD)?|TrueHD|Atmos|HDR(?:10\+)?|CHS|CEE|MP4|MKV)[\.\s_\-\]]*",
    re.I,
)


def get_tmdb_config() -> Dict[str, str]:
    return {
        "api_key": SettingsModel.get("tmdb_api_key", "") or "",
        "proxy": SettingsModel.get("tmdb_proxy", "") or "",
        "language": SettingsModel.get("tmdb_language", "zh-CN") or "zh-CN",
    }


def tmdb_enabled() -> bool:
    return bool(SettingsModel.get("tmdb_enabled", "1") != "0" and get_tmdb_config()["api_key"])


def clean_title_for_match(title: str) -> str:
    return _MATCH_NOISE.sub(" ", title or "").strip()


def _client(proxy: str = "", timeout: float = 15.0) -> httpx.AsyncClient:
    """构建 httpx 客户端（兼容新版 proxy= 与旧版 proxies= 参数）。"""
    if proxy:
        try:
            return httpx.AsyncClient(timeout=timeout, proxy=proxy)
        except TypeError:
            return httpx.AsyncClient(timeout=timeout, proxies=proxy)
    return httpx.AsyncClient(timeout=timeout)


async def _search(query: str, language: str, api_key: str, proxy: str) -> List[Dict[str, Any]]:
    url = f"{TMDB_API_BASE}/search/multi"
    params = {"api_key": api_key, "query": query, "language": language, "page": 1, "include_adult": "false"}
    async with _client(proxy) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
    results = [r for r in (data.get("results") or []) if r.get("media_type") in ("movie", "tv")]
    return results


def _pick_best(results: List[Dict[str, Any]], title: str, year: Optional[int]) -> Optional[Dict[str, Any]]:
    """打分选最佳匹配：标题重合 +10，年份 ±1 +8（±2 +4），外加热度加权。"""
    t = clean_title_for_match(title).lower().replace(" ", "")
    if not t:
        return None
    best, best_score = None, 0.0
    for r in results:
        name = (r.get("title") or r.get("name") or "").lower().replace(" ", "")
        orig = (r.get("original_title") or r.get("original_name") or "").lower().replace(" ", "")
        score = 0.0
        if t and (t in name or name in t):
            score += 10
        if t and (t in orig or orig in t):
            score += 6
        date = r.get("release_date") or r.get("first_air_date") or ""
        try:
            ry = int(date[:4])
        except (ValueError, TypeError):
            ry = None
        if year and ry:
            diff = abs(ry - int(year))
            if diff == 0:
                score += 8
            elif diff == 1:
                score += 4
            elif diff == 2:
                score += 2
            else:
                score -= 3
        score += min(float(r.get("popularity") or 0) / 200.0, 2.0)
        if score > best_score:
            best, best_score = r, score
    return best if best_score >= 6 else None  # 阈值：至少标题相关


async def _detail(tmdb_id: int, media_type: str, language: str, api_key: str, proxy: str) -> Dict[str, Any]:
    url = f"{TMDB_API_BASE}/{media_type}/{tmdb_id}"
    params = {"api_key": api_key, "language": language}
    async with _client(proxy) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()


async def scrape(title: str, year: Optional[int] = None,
                 category: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """TMDB 刮削：识别名称 → 中文名/年份/海报/简介/评分。

    返回 {tmdb_id, media_type, name, original_name, year, poster_url, overview, rating} 或 None。
    """
    cfg = get_tmdb_config()
    if not cfg["api_key"]:
        return None
    try:
        results = await _search(clean_title_for_match(title), cfg["language"], cfg["api_key"], cfg["proxy"])
        if not results:
            return None
        if category in ("movie", "tv"):
            filtered = [r for r in results if r.get("media_type") == category]
            results = filtered or results
        best = _pick_best(results, title, year)
        if not best:
            return None
        detail = await _detail(best["id"], best["media_type"], cfg["language"], cfg["api_key"], cfg["proxy"])
        date = detail.get("release_date") or detail.get("first_air_date") or ""
        poster_path = detail.get("poster_path") or ""
        return {
            "tmdb_id": str(detail.get("id") or ""),
            "media_type": best["media_type"],
            "name": detail.get("title") or detail.get("name") or title,
            "original_name": detail.get("original_title") or detail.get("original_name") or "",
            "year": int(date[:4]) if date[:4].isdigit() else year,
            "poster_url": f"{TMDB_IMAGE_BASE}/w500{poster_path}" if poster_path else "",
            "overview": (detail.get("overview") or "").strip(),
            "rating": round(float(detail.get("vote_average") or 0), 1),
        }
    except Exception as e:
        logger.warning(f"TMDB 刮削失败: {e}")
        return None


async def test_connection() -> Dict[str, Any]:
    """测试 TMDB 连通性：搜索一部已知电影。"""
    cfg = get_tmdb_config()
    if not cfg["api_key"]:
        return {"success": False, "message": "请先填写 TMDB API Key（在 themoviedb.org 免费申请）"}
    try:
        results = await _search("Inception", cfg["language"], cfg["api_key"], cfg["proxy"])
        if results:
            first = results[0]
            name = first.get("title") or first.get("name")
            return {"success": True, "message": f"连接正常，测试搜索命中: {name}"}
        return {"success": False, "message": "连接成功但搜索无结果，请检查 Key 是否有效"}
    except Exception as e:
        msg = str(e)
        if "401" in msg or "Unauthorized" in msg:
            msg = "API Key 无效（401）"
        elif "timeout" in msg.lower() or "connect" in msg.lower():
            msg = f"连接超时/失败，可能需要配置代理: {msg}"
        return {"success": False, "message": f"连接失败: {msg}"}
