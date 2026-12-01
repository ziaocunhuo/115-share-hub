"""
TMDB 识别与刮削服务（参考影搜 jysearch / CloudMediaHub 实现）。

- 配置存 settings 表：tmdb_api_key / tmdb_proxy / tmdb_language / tmdb_enabled
- /search/multi 搜标题 → 打分选最佳匹配 → /movie|tv/{id} 取详情
- 海报：https://image.tmdb.org/t/p/w500{poster_path}
- 国内访问 TMDB 通常需要代理，tmdb_proxy 支持 http(s):// 和 socks5://
"""
import asyncio
import os
import re
import time
import logging
from collections import defaultdict
from typing import Dict, Any, List, Optional, Tuple

import httpx

from database import SettingsModel

logger = logging.getLogger(__name__)

TMDB_API_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p"

# ---------- 频率控制（防 TMDB 限流） ----------
# 命中缓存的刮削不再出网；未命中的请求之间强制最小间隔。
CACHE_TTL = float(os.getenv("TMDB_CACHE_TTL", str(7 * 24 * 3600)))  # 成功结果缓存秒数
NEG_CACHE_TTL = float(os.getenv("TMDB_NEG_CACHE_TTL", "600"))  # 失败结果负缓存秒数
MIN_INTERVAL = float(os.getenv("TMDB_MIN_INTERVAL", "0.8"))  # 两次出网请求最小间隔（秒）
MAX_PER_MINUTE = int(os.getenv("TMDB_MAX_PER_MINUTE", "40"))  # 每分钟最多请求数
MAX_CACHE_ENTRIES = 2000

_cache: Dict[str, Tuple[float, Optional[Dict[str, Any]]]] = {}
_req_lock = asyncio.Lock()
_last_request = 0.0
_request_times: List[float] = []


def _cache_key(title: str, year: Optional[int], category: Optional[str],
               language: str) -> str:
    """缓存键：语言变了结果也会变，必须进键。"""
    return "|".join([
        (language or "").strip(),
        (category or "").strip(),
        (title or "").strip().lower(),
        str(year or ""),
    ])


def _cache_get(key: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """读缓存，返回 (是否命中, 值)。命中但值为 None 表示负缓存（近期失败过，别再打）。"""
    item = _cache.get(key)
    if not item:
        return False, None
    expire, value = item
    if expire < time.time():
        _cache.pop(key, None)
        return False, None
    return True, value


def _cache_set(key: str, value: Optional[Dict[str, Any]], ttl: float):
    if len(_cache) >= MAX_CACHE_ENTRIES:
        # 丢最老的一条
        oldest = min(_cache.items(), key=lambda kv: kv[1][0])[0]
        _cache.pop(oldest, None)
    _cache[key] = (time.time() + ttl, value)


def clear_cache():
    """清空刮削缓存（改了 TMDB 语言 / 分类规则后需要）。"""
    _cache.clear()


async def _throttle():
    """出网前限速：两次 TMDB 请求之间至少间隔 MIN_INTERVAL 秒，
    且每分钟不超过 MAX_PER_MINUTE 次（超出就排队等，避免撞 TMDB 限流）。
    """
    global _last_request
    async with _req_lock:
        while True:
            now = time.monotonic()
            # 清理 60s 窗口外的旧记录
            while _request_times and now - _request_times[0] > 60:
                _request_times.pop(0)
            wait = _last_request + MIN_INTERVAL - now
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            if len(_request_times) >= MAX_PER_MINUTE:
                # 本分钟配额用完，等最早那条滑出窗口
                await asyncio.sleep(max(0.1, 60 - (now - _request_times[0])))
                continue
            break
        _last_request = time.monotonic()
        _request_times.append(_last_request)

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
    await _throttle()
    async with _client(proxy) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
    results = [r for r in (data.get("results") or []) if r.get("media_type") in ("movie", "tv")]
    return results


def _pick_best(results: List[Dict[str, Any]], title: str, year: Optional[int]) -> Optional[Dict[str, Any]]:
    """打分选最佳匹配：标题重合 +10，年份 ±1 +8（±2 +4），外加热度加权。

    两级消歧：
    1) 按 tmdb id 聚合——同一部片在不同 language 下返回不同 title/original_title，
       合并它们的名称集合一起参与匹配（否则中文语言下英文片名永远匹配不上）。
    2) 按 original_title 聚簇消歧——同名不同片（如《君たちはどう生きるか》1960 版 vs 2023 版），
       有年份取年份最近的，无年份取热度最高的。
    """
    t = clean_title_for_match(title).lower().replace(" ", "")
    if not t:
        return None

    # 1) 按 id 聚合
    agg: Dict[Any, Dict[str, Any]] = {}
    for r in results:
        rid = r.get("id")
        if rid is None:
            continue
        cur = agg.get(rid)
        if cur is None:
            agg[rid] = {
                "r": r, "names": set(), "origs": set(),
                "year": _year_of(r), "pop": float(r.get("popularity") or 0),
            }
            cur = agg[rid]
        cur["names"].add((r.get("title") or r.get("name") or "").lower().replace(" ", ""))
        cur["origs"].add((r.get("original_title") or r.get("original_name") or "").lower().replace(" ", ""))
    if not agg:
        return None

    scored = []
    for rid, a in agg.items():
        names = {n for n in a["names"] if n}
        origs = {o for o in a["origs"] if o}
        score = 0.0
        # 短标题（≤2 字符，如 "25"）只允许完全相等，避免子串误命中
        if len(t) <= 2:
            if t in names or t in origs:
                score += 10
        else:
            if any(t in n or n in t for n in names):
                score += 10
            if any(t in o or o in t for o in origs):
                score += 6
        if year and a["year"]:
            diff = abs(a["year"] - int(year))
            if diff == 0:
                score += 8
            elif diff == 1:
                score += 4
            elif diff == 2:
                score += 2
            else:
                score -= 3
        score += min(a["pop"] / 200.0, 2.0)
        scored.append({
            "r": a["r"], "score": score, "year": a["year"], "pop": a["pop"],
            "orig": (sorted(origs)[0] if origs else (sorted(names)[0] if names else f"__{rid}")),
        })

    # 2) 同名作品聚簇消歧（同一 original_title 的不同 id = 不同作品）
    clusters: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for s in scored:
        clusters[s["orig"]].append(s)
    for members in clusters.values():
        if len(members) < 2:
            continue
        if year:
            members.sort(key=lambda s: (abs((s["year"] or 9999) - int(year)), -s["pop"]))
        else:
            members.sort(key=lambda s: -s["pop"])
        keep = members[0]
        for s in members[1:]:
            # 被淘汰者评分不得高于保留者太多（否则可能是不同作品）
            if keep["score"] - s["score"] <= 2:
                s["score"] -= 100

    best = max(scored, key=lambda s: s["score"])
    return best["r"] if best["score"] >= 6 else None  # 阈值：至少标题相关


def _year_of(r: Dict[str, Any]) -> Optional[int]:
    date = r.get("release_date") or r.get("first_air_date") or ""
    try:
        return int(date[:4])
    except (ValueError, TypeError):
        return None


async def _detail(tmdb_id: int, media_type: str, language: str, api_key: str, proxy: str) -> Dict[str, Any]:
    url = f"{TMDB_API_BASE}/{media_type}/{tmdb_id}"
    params = {"api_key": api_key, "language": language,
              "append_to_response": "keywords"}
    await _throttle()
    async with _client(proxy) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()


async def scrape(title: str, year: Optional[int] = None,
                 category: Optional[str] = None,
                 retries: int = 1) -> Optional[Dict[str, Any]]:
    """TMDB 刮削：识别名称 → 中文名/年份/海报/简介/评分。

    返回 {tmdb_id, media_type, name, original_name, year, poster_url, overview, rating} 或 None。

    防限流：
      - 同一 (语言, 分类, 标题, 年份) 直接走内存缓存，不出网（一部剧 50 集只打 1 次 TMDB）。
      - 未命中时强制最小请求间隔（MIN_INTERVAL）。
      - 失败结果进负缓存 10 分钟，避免同一个标题反复重试打接口。
    """
    cfg = get_tmdb_config()
    if not cfg["api_key"]:
        return None
    key = _cache_key(title, year, category, cfg["language"])
    hit, cached = _cache_get(key)
    if hit:
        return cached
    result = None
    for attempt in range(retries + 1):
        try:
            result = await _scrape_once(title, year, category, cfg)
            break
        except Exception as e:
            logger.warning(f"TMDB 刮削失败(第{attempt+1}次) {title!r}: {e!r}")
            if attempt < retries:
                await asyncio.sleep(1.0 + attempt)
    # 成功缓存 7 天，失败负缓存 10 分钟
    _cache_set(key, result, CACHE_TTL if result else NEG_CACHE_TTL)
    return result


async def _scrape_once(title: str, year: Optional[int], category: Optional[str],
                       cfg: Dict[str, str]) -> Optional[Dict[str, Any]]:
    query = clean_title_for_match(title)
    if not query:
        return None
    results = await _search(query, cfg["language"], cfg["api_key"], cfg["proxy"])
    # 中文语言下搜英文片名只返回中文标题（如 "The Boy and the Heron" → 「你想活出怎样的人生」），
    # 打分匹配不上 → 再用英文语言搜一次（返回原名 title/原名 original_title）。
    if results and not _pick_best(results, title, year):
        alt_lang = "en-US" if cfg["language"] != "en-US" else "zh-CN"
        alt = await _search(query, alt_lang, cfg["api_key"], cfg["proxy"])
        if alt:
            results = results + alt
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
    genres = [g.get("name") for g in (detail.get("genres") or []) if isinstance(g, dict)]
    # keywords 用于「儿童向」判定（TMDB genre 里没有「儿童」这一类，
    # 只靠 Family+Animation 会把《汪汪队立大功》《小猪佩奇》误判成「动漫」）
    keywords = [k.get("name") for k in ((detail.get("keywords") or {}).get("results") or [])
                if isinstance(k, dict)]
    return {
        "tmdb_id": str(detail.get("id") or ""),
        "media_type": best["media_type"],
        "name": detail.get("title") or detail.get("name") or title,
        "original_name": detail.get("original_title") or detail.get("original_name") or "",
        "year": int(date[:4]) if date[:4].isdigit() else year,
        "poster_url": f"{TMDB_IMAGE_BASE}/w500{poster_path}" if poster_path else "",
        "overview": (detail.get("overview") or "").strip(),
        "rating": round(float(detail.get("vote_average") or 0), 1),
        # genres 用于六分类判定（电影/电视剧/综艺/动漫/动画片/纪录片）
        "genres": genres,
        "keywords": keywords,
    }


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
