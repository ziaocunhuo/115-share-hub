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

# ISO 3166-1 国家/地区码 → 中文名。TMDB 即使 language=zh-CN，production_countries
# 返回的仍是英文国名，所以本地维护这张表来显示「美国/日本/中国大陆」。
# 覆盖高频影视出品地；未收录的码退回英文原名。
_COUNTRY_ZH = {
    "CN": "中国大陆", "HK": "中国香港", "TW": "中国台湾", "MO": "中国澳门",
    "US": "美国", "GB": "英国", "JP": "日本", "KR": "韩国", "IN": "印度",
    "FR": "法国", "DE": "德国", "IT": "意大利", "ES": "西班牙", "RU": "俄罗斯",
    "CA": "加拿大", "AU": "澳大利亚", "NZ": "新西兰", "BR": "巴西", "MX": "墨西哥",
    "TH": "泰国", "SG": "新加坡", "MY": "马来西亚", "ID": "印度尼西亚", "PH": "菲律宾",
    "VN": "越南", "NL": "荷兰", "BE": "比利时", "SE": "瑞典", "NO": "挪威", "DK": "丹麦",
    "FI": "芬兰", "PL": "波兰", "CZ": "捷克", "AT": "奥地利", "CH": "瑞士",
    "PT": "葡萄牙", "GR": "希腊", "TR": "土耳其", "IR": "伊朗", "IL": "以色列",
    "AR": "阿根廷", "CL": "智利", "CO": "哥伦比亚", "ZA": "南非", "EG": "埃及",
    "UA": "乌克兰", "IE": "爱尔兰", "LU": "卢森堡", "HU": "匈牙利", "RO": "罗马尼亚",
}


def _country_zh(code: str) -> str:
    code = (code or "").strip().upper()
    return _COUNTRY_ZH.get(code, code or "")


def _extract_origin_country(detail: Dict[str, Any]) -> str:
    """从 TMDB 详情提取出品地区中文串（如「美国/英国」）。

    优先用 origin_country（tv 此字段通常就是出品国，且不会因为合拍国过多而冗长）；
    movie 没有 origin_country 时回退 production_countries。
    """
    codes = [c for c in (detail.get("origin_country") or []) if isinstance(c, str) and c]
    if not codes:
        codes = [p.get("iso_3166_1") for p in (detail.get("production_countries") or [])
                 if isinstance(p, dict) and p.get("iso_3166_1")]
    seen, out = set(), []
    for c in codes:
        name = _country_zh(c)
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return "/".join(out)

# ---------- 频率控制（防 TMDB 限流） ----------
# 命中缓存的刮削不再出网；未命中的请求之间强制最小间隔。
CACHE_TTL = float(os.getenv("TMDB_CACHE_TTL", str(7 * 24 * 3600)))  # 成功结果缓存秒数
NEG_CACHE_TTL = float(os.getenv("TMDB_NEG_CACHE_TTL", "600"))  # 失败结果负缓存秒数
AIR_CACHE_TTL = float(os.getenv("TMDB_AIR_CACHE_TTL", "21600"))  # 播出日期缓存 6 小时（会变，不能缓存太久）
MIN_INTERVAL = float(os.getenv("TMDB_MIN_INTERVAL", "0.8"))  # 两次出网请求最小间隔（秒）
MAX_PER_MINUTE = int(os.getenv("TMDB_MAX_PER_MINUTE", "40"))  # 每分钟最多请求数
MAX_CACHE_ENTRIES = 2000

_cache: Dict[str, Tuple[float, Optional[Dict[str, Any]]]] = {}
_req_lock = asyncio.Lock()
_last_request = 0.0
_request_times: List[float] = []
# 按 key 去重并发出网：同一 tmdb_id 多个详情请求同时 miss 时，只让一个出网，
# 其余 await 同一个 future，避免重复打 TMDB + 重复写库。
_inflight: Dict[str, "asyncio.Future"] = {}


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


# 版本/版别后缀（V2、Unrated、Extended Cut …）：媒体库入库时按文件名解析出的名字
# 常把版本号带进来，直接拿去搜 TMDB 会整条搜不到（实测「惊天魔盗团 3 V2」「Street
# Fighter II The Animated Movie Unrated」都因此未命中）。
_EDITION_RE = re.compile(
    r"(?:^|[\s\.\-_\[])(?:V\d+|Unrated|Extended(?:\s+Cut)?|Remastered|IMAX|"
    r"Theatrical(?:\s+Cut)?|Director'?s\s+Cut)(?=$|[\s\.\-_\]])", re.I)

# 名字尾部粘连的播出日期（0117 / 20200117 / 2025.06.28），常见于综艺单期入库
_DATE_TAIL_RE = re.compile(
    r"(?:[\s\.\-_]|^)(?:(?:19|20)\d{2}[\s\.\-_]?)?(?:0[1-9]|1[0-2])[\s\.\-_]?(?:0[1-9]|[12]\d|3[01])"
    r"(?:[\s\.\-_]*第?\s*\d+\s*[期集])?[\s\.\-_]*$")

# 年份粘在标题里：「2018 咯咯咯鬼太郎」/「亚空大作战1983」
_YEAR_PREFIX_RE = re.compile(r"^(?P<y>(?:19|20)\d{2})[\s\.\-_]+(?P<rest>.{2,})$")
_YEAR_SUFFIX_RE = re.compile(r"^(?P<rest>.{2,}?)[\s\.\-_]*\(?(?P<y>(?:19|20)\d{2})\)?$")

# 中文名 + 英文名混排（「非正式卧谈 Informal Talks 0306」）：英文段才是 TMDB 可搜的
# 唯一标识。中文搜不到时改用「英文段 + 中文段里的片名」再搜一次。
_LATIN_SEG_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’:.\- ]{5,}")

# ---------- 深度清洗：剥盘搜/父目录链带进来的噪声 ----------
# 实测入库名常见：「微微一笑很倾城 [完结剧集] 高码][国语][中文字幕][145 38GB」
# 「疾风劲草 4K DV杜比视界 高码率」「🎬 后会友期 （上下集）」「《凡人修仙传之慕兰之战》【总」
# —— 原名整串喂 TMDB 全部 miss，剥掉噪声/括号残片/尾部集号后都能命中。
_DEEP_BRACKET_PAIRS = [
    ("【", "】"), ("[", "]"), ("〔", "〕"), ("〖", "〗"),
    ("（", "）"), ("(", ")"), ("「", "」"), ("『", "』"),
]
# 括号段内命中任一噪声词 → 整段剥；否则保留段内容（不误伤「蜘蛛侠（英雄无归）」副标题）
_DEEP_PAREN_NOISE = re.compile(
    r"(完结|剧集|高码|国语|粤语|中文字幕|字幕|4K|2160|1080|720|WEB-?DL|"
    r"H\.?26[45]|HEVC|x26[45]|DV|杜比|视界|GB|MB|总第|第\d|[上下]集|"
    r"未删减|完整版|合集|珍藏版|修复版|REMUX|BluRay|HDTV|\d+\s*GB)", re.I)
# 尾部集号 / 期号 / 体积
_DEEP_TAIL_EP_RE = re.compile(
    r"(?:[\s_\-]*总)?[\s_\-]*第?\s*\d+\s*[集期话回卷](?:[上下])?$|"
    r"[\s_\-]*[上下]集$|"
    r"[\s_\-]*\d+\s*GB$", re.I)
# 噪声 token：英文用边界断言防误删片名（如 "25"），中文直接匹配（粘连也能剥）
_DEEP_NOISE_EN = re.compile(
    r"(?<![A-Za-z0-9])(4K|2160[Pp]?|1080[Pp]?|720[Pp]?|DV|WEB-?DL|H\.?26[45]|"
    r"HEVC|x26[45]|REMUX|BluRay|HDTV)(?![A-Za-z0-9])")
_DEEP_NOISE_CN = re.compile(
    r"(高码率?|杜比视界?|完结剧集|国语|中文字幕|字幕|未删减|完整版|珍藏版|"
    r"修复版|合集)")
# 剥完括号/集号后的尾部残片：孤立数字（1-3 位集数/文件数）或单字噪声
_DEEP_TAIL_JUNK_RE = re.compile(r"[\s_\-]+\d{1,3}$|[\s_\-]+[总第上下全]$", re.I)
_DEEP_LEAD_EMOJI = re.compile(r"^[\s\U0001F000-\U0001FAFF\u2600-\u27BF\u2190-\u21FF]+")
# 「之XX」「:XX」副标题降级：主系列在 TMDB 无独立条目时，剥副标题只留主名
# （「凡人修仙传之慕兰之战」→「凡人修仙传」#243224）。非贪婪，在第一个分隔符切。
_DEEP_ZHI_FALLBACK_RE = re.compile(r"^(?P<main>[\u4e00-\u9fffA-Za-z0-9]{2,}?)[之:：].+$")


def deep_clean_title(title: str) -> str:
    """比 clean_title_for_match 更激进的清洗：剥噪声括号段、尾部集号、
    中文画质噪声词、前导 emoji。用于原名整串 miss 时的高优先级兜底候选。"""
    s = (title or "").strip()
    if not s:
        return ""
    for ch in "《》「」『』":
        s = s.replace(ch, "")
    s = _DEEP_LEAD_EMOJI.sub("", s)
    for o, c in _DEEP_BRACKET_PAIRS:
        pat = re.compile(re.escape(o) + r"([^" + re.escape(o) + re.escape(c) + r"]*)" + re.escape(c))
        s = pat.sub(lambda m: " " if _DEEP_PAREN_NOISE.search(m.group(1)) else (" " + m.group(1) + " "), s)
    for o, c in _DEEP_BRACKET_PAIRS:
        s = s.replace(o, " ").replace(c, " ")
    for _ in range(3):
        ns = _DEEP_TAIL_EP_RE.sub("", s).strip(" .-_·")
        if ns == s:
            break
        s = ns
    s = _DEEP_NOISE_EN.sub(" ", s)
    s = _DEEP_NOISE_CN.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" .-_·")
    for _ in range(2):
        ns = _DEEP_TAIL_JUNK_RE.sub("", s).strip(" .-_·")
        if ns == s:
            break
        s = ns
    return s


def _title_variants(title: str, year: Optional[int]) -> List[Tuple[str, Optional[int]]]:
    """生成候选搜索词，按命中优先级排序，命中即停。

    顺序：原名 → 深度清洗（剥噪声括号/集号/画质词）→「之/：」副标题降级
    → 去版别 → 剥日期/拆年份 → 英文段兜底。
    候选最多 5 个：原名 miss 不代表识别不出，多给干净候选一次机会；
    但同一 (原始标题,年份) 只刮一次（scrape 的缓存键用原始标题），
    候选多几个只是在那次内部依次试，不会重复出网。
    """
    out: List[Tuple[str, Optional[int]]] = []

    def add(t: str, y: Optional[int]):
        t = (t or "").strip(" .-_·")
        t = re.sub(r"\s+", " ", t).strip()
        if t and (t.lower(), y) not in [(x[0].lower(), x[1]) for x in out]:
            out.append((t, y))

    base = (title or "").strip()
    add(base, year)
    # 深度清洗：原名整串带噪声 miss 时的主力候选（实测覆盖微微一笑/疾风劲草/后会友期）
    deep = deep_clean_title(base)
    add(deep, year)
    # 「之XX」副标题降级：深度清洗仍 miss 时试主系列名（凡人修仙传之慕兰之战 → 凡人修仙传）
    m_zhi = _DEEP_ZHI_FALLBACK_RE.match(deep)
    if m_zhi:
        add(m_zhi.group("main"), year)
    no_edition = re.sub(r"\s+", " ", _EDITION_RE.sub(" ", base)).strip(" .-_·")
    add(no_edition, year)
    for src in (no_edition, base):
        stripped = _DATE_TAIL_RE.sub("", src).strip(" .-_·")
        if stripped and stripped != src:
            add(stripped, year)
        m = _YEAR_PREFIX_RE.match(src)
        if m:
            add(m.group("rest"), year or int(m.group("y")))
        m = _YEAR_SUFFIX_RE.match(src)
        if m and len(m.group("rest")) >= 2:
            add(m.group("rest"), year or int(m.group("y")))
    # 英文段兜底放在最后：中文名+英文名混排时，中文整串搜不到而英文能搜到
    for t, y in list(out):
        m = _LATIN_SEG_RE.search(t)
        if m:
            seg = re.sub(r"\s+\d{3,4}$", "", m.group(0)).strip()
            if len(seg) >= 6 and seg.lower() != t.lower():
                add(seg, y)
    return out[:5]


def _client(proxy: str = "", timeout: float = 30.0) -> httpx.AsyncClient:
    """构建 httpx 客户端（兼容新版 proxy= 与旧版 proxies= 参数）。

    默认超时 30s：实测 TMDB 经代理首次连通可要 12s+，用 15s 会频繁
    ConnectTimeout，而刮削失败会进 10 分钟负缓存，一部作品整轮都识别不出来。
    """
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


def _norm_candidate(r: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """把 TMDB search/multi 的一条原始结果整理成干净的候选对象。"""
    rid = r.get("id")
    mt = r.get("media_type")
    if rid is None or mt not in ("movie", "tv"):
        return None
    date = r.get("release_date") or r.get("first_air_date") or ""
    poster_path = r.get("poster_path") or ""
    return {
        "tmdb_id": str(rid),
        "media_type": mt,
        "name": r.get("title") or r.get("name") or "",
        "original_name": r.get("original_title") or r.get("original_name") or "",
        "year": int(date[:4]) if date[:4].isdigit() else None,
        "poster_url": f"{TMDB_IMAGE_BASE}/w500{poster_path}" if poster_path else "",
        "overview": (r.get("overview") or "").strip(),
        "rating": round(float(r.get("vote_average") or 0), 1),
        "popularity": float(r.get("popularity") or 0),
    }


async def search_candidates(query: str, limit: int = 12) -> Optional[List[Dict[str, Any]]]:
    """用户手动搜 TMDB 选结果绑定时用：返回候选列表（已按热度排序、跨语言去重）。

    与 scrape 的区别：不自动选最佳、不裁简介，把选择权交给用户。
    中文 + 英文各搜一次按 id 合并（中文语言下英文片名可能只回空或回中文名）。
    返回 None 表示两种语言都请求失败（代理/网络问题）；[] 表示真无结果。
    """
    cfg = get_tmdb_config()
    if not cfg["api_key"] or not (query or "").strip():
        return []
    by_id: Dict[str, Dict[str, Any]] = {}
    ok_once = False
    for lang in (cfg["language"], "en-US" if cfg["language"] != "en-US" else "zh-CN"):
        try:
            raw = await _search(query.strip(), lang, cfg["api_key"], cfg["proxy"])
            ok_once = True
        except Exception as e:
            logger.info("TMDB 搜索失败 lang=%s q=%r: %r", lang, query, e)
            continue
        for r in raw:
            c = _norm_candidate(r)
            if not c:
                continue
            # 同 id 跨语言合并：优先保留有中文名的那条，简介取非空的
            old = by_id.get(c["tmdb_id"])
            if old is None:
                by_id[c["tmdb_id"]] = c
            else:
                if not old["name"] and c["name"]:
                    old["name"] = c["name"]
                if not old["overview"] and c["overview"]:
                    old["overview"] = c["overview"]
                if not old["poster_url"] and c["poster_url"]:
                    old["poster_url"] = c["poster_url"]
    out = list(by_id.values())
    out.sort(key=lambda x: -x.get("popularity", 0))
    if not ok_once:
        return None  # 两种语言都失败，区别于真无结果
    return out[:limit]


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
            # 子串匹配要区分方向：若结果是查询名的**超集**（查询词只是它的一段），
            # 多半是衍生/花絮条目（Peaky Blinders → "Untitled Peaky Blinders Sequel"，
            # 原条目叫「浴血黑帮」只在 original_name 里对上），必须大幅降分；
            # 反过来结果名是查询词的一段（查询词带集名/字幕组尾巴）才是正常情况。
            def _name_score(cands: set, exact_pts: float, sub_pts: float) -> float:
                best = 0.0
                for n in cands:
                    if n == t:
                        return exact_pts
                    if n in t:                       # 结果名是查询词的片段
                        best = max(best, exact_pts - 1)
                    elif t in n:                     # 查询词是结果名的片段
                        if len(n) <= len(t) * 1.5:   # 长度接近才可能是同一作品
                            best = max(best, sub_pts)
                        else:                        # 明显是更长的衍生条目
                            best = max(best, 1.0)
                return best
            score += _name_score(names, 10.0, 8.0)
            score += _name_score(origs, 10.0, 6.0)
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


async def detail_by_id(tmdb_id: Any, media_type: str = "",
                       retries: int = 2) -> Optional[Dict[str, Any]]:
    """按 TMDB id 直取详情，跳过「按标题搜索 + 打分匹配」。

    文件名自带 `(tmdbid=106449)` / `{tmdb-60192}` 标注时用它：搜索匹配按标题

    打分，中英文名/同名衍生作品极易匹配失败（实测「凡人修仙传」→ 无结果），
    而标注里的 id 是唯一可靠身份。

    :param media_type: "tv"/"movie" 优先尝试的类型；空则先 tv 再 movie。
    :param retries: 网络抖动重试次数（代理 15s 超时偶发，一次失败就负缓存
                    10 分钟会让整部作品在窗口内都识别不出来）。
    """
    sid = str(tmdb_id or "").strip()
    cfg = get_tmdb_config()
    if not sid or not cfg["api_key"]:
        return None
    key = f"id|{sid}|{cfg['language']}"
    hit, cached = _cache_get(key)
    if hit:
        return cached
    try:
        tid = int(sid)
    except (TypeError, ValueError):
        return None

    async def _fetch() -> Optional[Dict[str, Any]]:
        types = [media_type] if media_type in ("tv", "movie") else []
        types += [x for x in ("tv", "movie") if x not in types]
        for mt in types:
            detail = None
            for attempt in range(retries + 1):
                try:
                    detail = await _detail(tid, mt, cfg["language"], cfg["api_key"], cfg["proxy"])
                    break
                except Exception as e:
                    logger.info("TMDB 按 id 取详情失败 %s/%s(第%d次): %r",
                                sid, mt, attempt + 1, e)
                    if attempt < retries:
                        await asyncio.sleep(1.0 + attempt)
            if not detail:
                continue
            date = detail.get("release_date") or detail.get("first_air_date") or ""
            poster_path = detail.get("poster_path") or ""
            genres = [g.get("name") for g in (detail.get("genres") or []) if isinstance(g, dict)]
            keywords = [k.get("name") for k in ((detail.get("keywords") or {}).get("results") or [])
                        if isinstance(k, dict)]
            # 剧集级字段（movie 无这些键，统一 None）：供媒体库详情展示「共 N 集 / 最新一集」
            total_episodes = detail.get("number_of_episodes")
            total_seasons = detail.get("number_of_seasons")
            lea = detail.get("last_episode_to_air") or {}
            last_episode = lea.get("episode_number") if isinstance(lea, dict) else None
            out = {
                "tmdb_id": str(detail.get("id") or sid),
                "media_type": mt,
                "name": detail.get("title") or detail.get("name") or "",
                "original_name": detail.get("original_title") or detail.get("original_name") or "",
                "year": int(date[:4]) if date[:4].isdigit() else None,
                "poster_url": f"{TMDB_IMAGE_BASE}/w500{poster_path}" if poster_path else "",
                "overview": (detail.get("overview") or "").strip(),
                "rating": round(float(detail.get("vote_average") or 0), 1),
                "genres": genres,
                "keywords": keywords,
                "total_episodes": int(total_episodes) if total_episodes else None,
                "total_seasons": int(total_seasons) if total_seasons else None,
                "last_episode": int(last_episode) if last_episode else None,
                "origin_country": _extract_origin_country(detail),
            }
            _cache_set(key, out, CACHE_TTL)
            return out
        _cache_set(key, None, NEG_CACHE_TTL)
        return None

    # single-flight：同 key 并发只出网一次（详情打开 / 刮削 / 多标签页可能同时请求）
    fut = _inflight.get(key)
    if fut is None:
        fut = asyncio.get_event_loop().create_future()
        _inflight[key] = fut
        try:
            fut.set_result(await _fetch())
        except Exception as e:
            if not fut.done():
                fut.set_exception(e)
            raise
        finally:
            _inflight.pop(key, None)
    return await fut


async def scrape(title: str, year: Optional[int] = None,
                 category: Optional[str] = None,
                 retries: int = 1) -> Optional[Dict[str, Any]]:
    """TMDB 刮削：识别名称 → 中文名/年份/海报/简介/评分。

    返回 {tmdb_id, media_type, name, original_name, year, poster_url, overview, rating} 或 None。

    防限流：
      - 同一 (语言, 分类, 标题, 年份) 直接走内存缓存，不出网（一部剧 50 集只打 1 次 TMDB）。
      - 未命中时强制最小请求间隔（MIN_INTERVAL）。
      - 失败结果进负缓存 10 分钟，避免同一个标题反复重试打接口。
    标题变体（去版别/剥日期/拆年份）见 _title_variants：原名不中才继续试，
    最多 3 个候选。
    """
    cfg = get_tmdb_config()
    if not cfg["api_key"]:
        return None
    key = _cache_key(title, year, category, cfg["language"])
    hit, cached = _cache_get(key)
    if hit:
        return cached
    result = None
    for cand, cand_year in _title_variants(title, year):
        for attempt in range(retries + 1):
            try:
                result = await _scrape_once(cand, cand_year, category, cfg)
                break
            except Exception as e:
                logger.warning(f"TMDB 刮削失败(第{attempt+1}次) {cand!r}: {e!r}")
                if attempt < retries:
                    await asyncio.sleep(1.0 + attempt)
        if result:
            break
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
    # 空结果也要重试一次：中文语言下「Informal Talks」这类英文检索词可能只回中文名或回空，
    # 换 en-US 才能拿到与查询词同名的条目。
    if not results or not _pick_best(results, title, year):
        alt_lang = "en-US" if cfg["language"] != "en-US" else "zh-CN"
        alt = await _search(query, alt_lang, cfg["api_key"], cfg["proxy"])
        if alt:
            results = results + alt
    if not results:
        return None
    best = None
    if category in ("movie", "tv"):
        filtered = [r for r in results if r.get("media_type") == category]
        if filtered:
            best = _pick_best(filtered, title, year)
        if not best:
            # 入库分类常常是错的（规则把剧集单集判成 movie），按分类过滤后没命中
            # 就退回全量结果再挑一次，分类后面会按 genre 重判。
            best = _pick_best(results, title, year)
    else:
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
    total_episodes = detail.get("number_of_episodes")
    total_seasons = detail.get("number_of_seasons")
    lea = detail.get("last_episode_to_air") or {}
    last_episode = lea.get("episode_number") if isinstance(lea, dict) else None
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
        "total_episodes": int(total_episodes) if total_episodes else None,
        "total_seasons": int(total_seasons) if total_seasons else None,
        "last_episode": int(last_episode) if last_episode else None,
    }


async def get_tv_season_air_dates(tmdb_id: Any, season: int = 1) -> List[Dict[str, Any]]:
    """取某季每集的播出日期（追剧日历用来判断「下次更新是哪天」）。

    走 /tv/{id}/season/{n}；缓存 6 小时（播出日期会变动，不能像刮削那样缓存 7 天）。
    返回 [{episode, air_date, name}]，失败返回 []（不抛，追剧侧按「没有日期」兜底）。
    """
    sid = str(tmdb_id or "").strip()
    if not sid:
        return []
    cfg = get_tmdb_config()
    if not cfg["api_key"]:
        return []
    try:
        sn = int(season or 1)
    except (TypeError, ValueError):
        sn = 1
    key = f"air|{sid}|{sn}|{cfg['language']}"
    hit, cached = _cache_get(key)
    if hit:
        return list((cached or {}).get("episodes") or [])
    url = f"{TMDB_API_BASE}/tv/{sid}/season/{sn}"
    params = {"api_key": cfg["api_key"], "language": cfg["language"]}
    try:
        await _throttle()
        async with _client(cfg["proxy"]) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
    except Exception as e:
        logger.warning(f"TMDB 取播出日期失败 tv={sid} season={sn}: {e!r}")
        _cache_set(key, None, NEG_CACHE_TTL)
        return []
    episodes = []
    for ep in (data.get("episodes") or []):
        if not isinstance(ep, dict):
            continue
        air = (ep.get("air_date") or "").strip()
        if not air:
            continue  # 未定档的集不要，否则会把「下次更新」算错
        try:
            num = int(ep.get("episode_number") or 0)
        except (TypeError, ValueError):
            continue
        if num <= 0:
            continue
        episodes.append({"episode": num, "air_date": air,
                         "name": (ep.get("name") or "").strip()})
    episodes.sort(key=lambda x: x["episode"])
    _cache_set(key, {"episodes": episodes}, AIR_CACHE_TTL)
    return episodes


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
