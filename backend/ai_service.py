"""
AI 识别分类改名服务。

- OpenAI 兼容接口（/v1/chat/completions），配置存 settings 表：ai_api_url / ai_api_key / ai_model
- 文件名识别：LLM 优先，正则兜底；输出统一结构：
  {title, original_title, year, season, episode, category, new_name, confidence, source}
  category 取六分类键：movie/tv/variety/anime/cartoon/doc
- 规范命名规则：
    电影:  Title (Year).ext
    剧集:  Title (Year) S01E01.ext
"""
import json
import re
import logging
from typing import Dict, Any, List, Optional, Tuple

import httpx

from database import SettingsModel
import category_rules

logger = logging.getLogger(__name__)

VIDEO_EXT = ".mp4 .mkv .avi .ts .m2ts .mov .wmv .flv .iso .strm".split()

# ---------- 正则兜底解析 ----------

_TV_PATTERNS = [
    # S01E01 / s1e1（允许出现在文件名开头，如 "S01E06.mkv"）
    (re.compile(r"(?:^|[\.\s_\-\[])S(\d{1,2})E(\d{1,3})[\.\s_\-\]]?", re.I), "se"),
    (re.compile(r"(?:^|[\.\s_\-\[])S(\d{1,2})\.?E(\d{1,3})", re.I), "se"),
    # EP01 / E01
    (re.compile(r"(?:^|[\.\s_\-\[])(?:EP?)(\d{1,3})[\.\s_\-\]]?", re.I), "ep"),
    # 第X季第Y集 / 第Y集
    (re.compile(r"第\s*(\d{1,2})\s*季.*?第\s*(\d{1,4})\s*[集话話]"), "cn_se"),
    (re.compile(r"第\s*(\d{1,4})\s*[集话話]"), "cn_ep"),
    (re.compile(r"(\d{1,2})x(\d{1,3})[\.\s\-]", re.I), "x_se"),
]
_YEAR_RE = re.compile(r"[\.\(\uFF08\s\[]((?:19|20)\d{2})[\.\)\uFF09\s\]]?")
_TITLE_NOISE = re.compile(
    r"[\.\s_\-\[](?:4K|2160p|1080p|720p|480p|SDR|HDR|BluRay|BDRip|WEB-?DL|WEB\s*REPACK|REPACK|"
    r"HDTV|DVDRip|REMUX|Ultra\s*HD|UHD|原盘|洗码|DoVi|H\.?26[45]|HEVC|AVC|x26[45]|"
    r"AAC|FLAC|DTS(?:-HD)?(?:\.?MA)?|TrueHD|Atmos|DDP?5?\.?1|10\s*bit|HDR(?:10\+)?|"
    r"CAMRip|HDCAM|HDTS|DVTS|TELESYNC|WORKPRINT|SCREENER)"
    r"[\.\s_\-\]]*",
    re.I,
)
# 尾部残留技术标记（循环剥离，处理 "... 2160p 10bit HDR" 这类连续情况）
_NOISE_TAIL = re.compile(
    r"\s*(?:4K|2160p|1080p|720p|480p|BluRay|BDRip|WEB-?DL|WEB\s*REPACK|REPACK|"
    r"HDTV|DVDRip|WEBRip|REMUX|Ultra\s*HD|UHD|原盘|洗码|DoVi|H\.?26[45]|HEVC|AVC|"
    r"x26[45]|AAC|FLAC|DTS(?:-HD)?(?:\.?MA)?|TrueHD|Atmos|DDP?5?\.?1|10\s*bit|"
    r"HDR(?:10\+)?|CAMRip|HDCAM|HDTS|DVTS|TELESYNC|WORKPRINT|SCREENER|CAM|TELE|TS|"
    r"国粤双语|国语|国配|简繁|特效字幕|内嵌|无水印|无广告)\s*$",
    re.I,
)
_EMPTY_BRACKETS = re.compile(r"[\(\[]\s*[\)\]]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 发布信息类中文关键词（出现在方括号里说明是字幕组/压制信息，不是片名）
_RELEASE_CN_RE = re.compile(
    r"简繁|特效|字幕|内嵌|中字|压制|修复|收藏版|版本|字幕组|国语|粤语|配音|"
    r"无水印|无广告|蓝光|高清|片源|碟片|合集|打包|重制|加长版|原盘|洗码|修正|外挂"
)


def _split_bracket_blocks(text: str) -> Tuple[str, List[str]]:
    """分离方括号块。返回 (去掉方括号内容的剩余文本, 按出现顺序的块内容列表)。支持嵌套。"""
    blocks: List[str] = []
    out: List[str] = []
    depth = 0
    start = -1
    for i, c in enumerate(text):
        if c == "[":
            if depth == 0:
                start = i
            depth += 1
        elif c == "]" and depth > 0:
            depth -= 1
            if depth == 0:
                blocks.append(text[start + 1:i])
        elif depth == 0:
            out.append(c)
    if depth > 0 and start >= 0:
        out.append(text[start:])
    return "".join(out), blocks


def _bracket_candidates(blocks: List[str]) -> List[str]:
    """从方括号块里挑标题候选：截掉块内的发布规格串，只留头部文字。"""
    cands: List[str] = []
    for b in blocks:
        head = b.strip()
        if not head:
            continue
        tb = _TECH_BOUNDARY.search(head)
        if tb:
            head = head[:tb.start()]
        head = head.strip(" ._-")
        if len(head) < 2:
            continue
        if _RELEASE_CN_RE.search(head):
            continue
        if not re.search(r"[A-Za-z\u4e00-\u9fff]", head):
            continue
        cands.append(head)
    return cands


def _clean_title(text: str, year: Optional[int] = None) -> str:
    """清洗标题：去技术标记 / 季集标记 / 年份 / 画质标签 / 版本号 / 组名后缀。"""
    t = text
    # 去零宽/方向控制字符（文件名里常有 U+200E 左到右标记）
    t = re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff]", "", t)
    # 去技术标记、去季集标记、分隔符转空格
    t = _TITLE_NOISE.sub(" ", t)
    t = re.sub(
        r"[\.\s_\-\[]*(?:S\d{1,2}E?\d{0,3}|EP?\d{1,3}|第\d{1,2}季|第\d{1,4}[集话話])[\.\s_\-\]]*",
        " ", t, flags=re.I)
    # 去掉年份（连同括号，避免留下 "( )" 空括号）。含全角括号。
    if year:
        t = re.sub(r"[\.\(\[\s_\-（]" + str(year) + r"[\.\)\]\s_\-）]?", " ", t)
    # 剥 "(年份)" / "(Unknown)" / "(未知)" 这类括号段：标准命名已把年份括进括号，
    # 二次解析标准名时若不剥，"(Unknown)" 会被吞进 title（Unknown 非数字，年份剥离跳过）。
    # 只剥纯数字年份或占位词括号，保留 "(Parasite)" 这类双语原名括号。
    t = re.sub(
        r"\s*[\(\[]\s*(?:(?:19|20)\d{2}|Unknown|未知|不详|null|None)\s*[\)\]]",
        " ", t, flags=re.I)
    t = re.sub(
        r"\s*[（【]\s*(?:(?:19|20)\d{2}|Unknown|未知|不详|null|None)\s*[）】]",
        " ", t, flags=re.I)
    # 剥画质方括号标签【4K HDR】、花括号元信息 {tmdb-60192}
    t = re.sub(r"【[^】]*】", " ", t)
    t = re.sub(r"\{[^}]*\}", " ", t)
    # 剥未闭合的画质标签残片（如 "【4K DV"——技术边界截断后剩下的半个标签）。
    # 只剥含画质/技术词的残片，避免误伤 "【导演剪辑版】" 这类中文说明。
    t = re.sub(
        r"[【\[]\s*(?:\d{3,4}[pi]|4K|UHD|BluRay|BDRip|WEB-?DL|WEBRip|HDTV|REMUX|"
        r"HEVC|AVC|x26[45]|10\s*bit|DoVi|HDR|DV|AAC|FLAC|Atmos|DTS)[^\]】]*",
        " ", t, flags=re.I)
    # 剥末尾版本号（2.0 / 2160p.10bit 这类点号分隔的规格）
    t = re.sub(r"[\.\-_]?\d+\.\d+$", " ", t)
    # 剥末尾分卷计数 (2) / (11)
    t = re.sub(r"\(\d{1,3}\)\s*$", " ", t)
    # 剥组名后缀（-GHD洗码1 / -GROUP2）；不能误伤 "Spider-Man" 这类带连字符的片名
    t = re.sub(r"[\.\-_][\w\u4e00-\u9fff]*(?:洗码|组)\d*$", " ", t)
    t = re.sub(r"[\.\-_]\d{1,3}$", " ", t)
    t = re.sub(r"[\._]+", " ", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -_.[]()")
    # 点转空格后留下的版本号拆片（如 "2 0"），去掉尾部孤立的 "数字 数字"
    t = re.sub(r"\s+\d{1,2}\s+\d{1,2}\s*$", " ", t).strip(" -_.[]()")
    # 循环剥尾部残留技术标记（"... 2160p 10bit HDR" 连续情况）
    prev = None
    while prev != t:
        prev = t
        t = _NOISE_TAIL.sub("", t).strip(" -_.[]()")
    # 去掉年份/标记剥离后留下的空括号 "[]" "( )"
    t = _EMPTY_BRACKETS.sub(" ", t)
    return re.sub(r"\s{2,}", " ", t).strip(" -_.[]()")


# 技术发布边界：首次出现分辨率/片源/编码/音轨关键词的位置——其前面是标题+年份+季集，
# 后面全是发布技术信息（点号分隔的规格串）。在这截断，避免技术词被吞进 title。
# 用前瞻要求后面是分隔符或结尾，防止 "Atmos7" 这类粘连匹配失败。
# 注意：不在这里按「4位年份」截断——《银翼杀手 2049》《2001太空漫游》片名里就含年份，
# 截断会误删片名；年份交给 TMDB/regex 后续单独提取剥离。
_TECH_BOUNDARY = re.compile(
    r"[\.\s_\-\[\(【（](?:2160[pi]|1080[pi]|720[pi]|480[pi]|4K|UHD|BluRay|BDRip|WEB-?DL|"
    r"WEBRip|WEB\s*REPACK|REPACK|HDTV|DVDRip|REMUX|H\.?26[45]|HEVC|AVC|x26[45]|10\s*bit|"
    r"DoVi|HDR(?:10\+)?|DTS(?:-HD)?(?:\.?MA)?|TrueHD|Atmos|DDP?5?\.?1|AAC|FLAC)"
    r"(?=[\.\s_\-\]\)）】]|$)",
    re.I,
)


def regex_parse(file_name: str, fallback_title: Optional[str] = None) -> Dict[str, Any]:
    """纯正则解析文件名（AI 不可用/失败时的兜底）。

    :param fallback_title: 标题兜底（一般是父目录名）。文件名本身只有集号时用它当剧名。
    """
    name = file_name.strip()
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name)

    season = episode = None
    for pat, kind in _TV_PATTERNS:
        m = pat.search(stem)
        if m:
            if kind == "se":
                season, episode = int(m.group(1)), int(m.group(2))
            elif kind == "x_se":
                season, episode = int(m.group(1)), int(m.group(2))
            elif kind == "cn_se":
                season, episode = int(m.group(1)), int(m.group(2))
            elif kind == "ep" and season is None:
                episode = int(m.group(1))
                season = 1
            elif kind == "cn_ep" and episode is None:
                episode = int(m.group(1))
                season = season or 1
            break

    year = None
    ym = _YEAR_RE.search(stem)
    if ym:
        year = int(ym.group(1))
    # 文件名没有年份 → 从父目录名取（源目录常见「父目录=剧名 (年份)」）
    if not year and fallback_title:
        yp = _YEAR_RE.search(fallback_title)
        if yp:
            year = int(yp.group(1))

    # 清洗标题：先剥所有方括号标签块（[组名][字幕][规格][Remux] 几乎都是发布信息，
    # 不是标题；不剥的话 _TITLE_NOISE 只认已知技术词，[小海封装]/[68G]/[国配特效字幕]
    # 会被全吞进 title，导致 TMDB 搜不到、输出 (Unknown)）。画质从原始名独立提取，
    # 不受方括号剥离影响。循环剥以处理嵌套，再清残留孤立括号。
    # 方括号块拆出来单独存：如果剥完标题空了，说明片名就在方括号里（如 [看见恶魔][...]），
    # 这时用第一个「像片名」的方括号块当标题候选。
    rest, blocks = _split_bracket_blocks(stem)
    bracket_cleaned = re.sub(r"[\[\]]", " ", rest)
    # 技术发布边界截断：首次出现分辨率/片源/编码/音轨关键词之后全是发布规格
    # （点号分隔的 "2160P.UHD.BluRay.Remux..." 串），丢给画质提取器单独处理，
    # 不进 title 清洗，避免技术词污染标题（《蜘蛛侠...2026.2160P...》→ 保留标题）。
    tb = _TECH_BOUNDARY.search(bracket_cleaned)
    bracket_cleaned = bracket_cleaned[:tb.start()] if tb else bracket_cleaned
    title = _clean_title(bracket_cleaned, year)

    # 标题为空 → 尝试方括号候选（如 "[看见恶魔][简繁中字][...]" → 看见恶魔）
    if not title:
        for cand in _bracket_candidates(blocks):
            c = _clean_title(cand, year)
            if c:
                title = c
                break
    # 仍然为空 → 用父目录名兜底（源目录里常见「父目录=剧名，文件=裸集号」）
    if not title and fallback_title:
        title = _clean_title(fallback_title, year)

    # 标题只剩年份 → 无效标题（避免生成 "2026 (2012)" 这种空壳作品名）
    # 仅当这个年份就是本次解析出的年份时才算残留（否则 "2001" 这种真片名会被误杀）
    if title and year and re.fullmatch(r"(?:19|20)\d{2}", title.strip()):
        title = ""

    is_tv = episode is not None or season is not None
    category = "tv" if is_tv else "movie"
    safe_title = re.sub(r'[\\/:*?"<>|]', " ", title or "").strip()
    # 识别不出真实标题（文件名只有集号/技术信息）→ 显式标记，交由调用方决定跳过
    unidentified = not safe_title

    if is_tv:
        new_name = f"{safe_title} ({year or 'Unknown'}) S{season or 1:02d}E{episode or 1:02d}"
    else:
        new_name = f"{safe_title} ({year or 'Unknown'})"
    return {
        "title": safe_title,
        "year": year,
        "season": season,
        "episode": episode,
        "category": category,
        "new_name": new_name,
        "confidence": 0.6,
        "source": "regex",
        "unidentified": unidentified,
        "stem": stem,
    }


def _extract_json(text: str) -> Optional[Any]:
    """从 LLM 回复里提取 JSON（容忍 ```json 包裹 / 前后杂文）。"""
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.+?)\s*```", text, re.S)
    if m:
        text = m.group(1)
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=-1)
    if start < 0:
        return None
    try:
        return json.loads(text[start:])
    except Exception:
        # 截到最后一个 ] 或 }
        for end_ch in ("]", "}"):
            end = text.rfind(end_ch)
            if end > start:
                try:
                    return json.loads(text[start:end + 1])
                except Exception:
                    continue
    return None


async def _call_llm(api_url: str, api_key: str, model: str, user_prompt: str,
                    timeout: float = 60.0, system: Optional[str] = None) -> str:
    url = api_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions" if url.endswith("/v1") else url.rsplit("/v1", 1)[0] + "/v1/chat/completions"
    if system is None:
        system = _SYSTEM_PROMPT
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": user_prompt})
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model, "messages": messages, "temperature": 0.1},
        )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]


_SYSTEM_PROMPT = """你是影视文件名识别引擎。对输入的每个视频文件名，识别出：
title(中文或原名标题，不含年份和集数), year(年份数字，无则null), season(季数字，无则null), episode(集数字，无则null), category。
category 只能取以下六个之一："movie"(电影) "tv"(电视剧) "variety"(综艺/真人秀) "anime"(动漫/动画作品) "cartoon"(儿童动画片) "doc"(纪录片)。
判定规则：
- 有集数信息(如S01E01/第X集/EP01)或明确剧名结构 → tv/variety/anime/cartoon/doc 之一，否则 movie。
- 综艺、真人秀、脱口秀、比赛节目 → variety。
- 动画作品且面向儿童/低龄(儿童动画、少儿频道内容) → cartoon；面向青少年/成人(番剧、动画电影) → anime。
- 纪录片、纪实节目 → doc。
只输出 JSON 数组，每个元素 {"index": 序号, "title": "...", "year": 数字或null, "season": 数字或null, "episode": 数字或null, "category": "movie"|"tv"|"variety"|"anime"|"cartoon"|"doc"}，不要输出任何其它文字。"""


def _merge_llm_result(llm_item: Dict[str, Any], fallback: Dict[str, Any], file_name: str) -> Dict[str, Any]:
    """LLM 结果 + 正则兜底合并。"""
    stem = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", file_name.strip())
    title = str(llm_item.get("title") or fallback["title"]).strip()
    year = llm_item.get("year") or fallback.get("year")
    season = llm_item.get("season") if llm_item.get("season") is not None else fallback.get("season")
    episode = llm_item.get("episode") if llm_item.get("episode") is not None else fallback.get("episode")
    raw_cat = llm_item.get("category")
    if raw_cat and category_rules.is_valid_category(raw_cat):
        category = category_rules.normalize_category(raw_cat)
    else:
        category = category_rules.normalize_category(fallback["category"])
    # 有集号但被判成电影 → 归到电视剧（电影不会有分集）
    if (season or episode) and category == "movie":
        category = "tv"
    safe_title = re.sub(r'[\\/:*?"<>|]', " ", str(title)).strip() or re.sub(r'[\\/:*?"<>|]', " ", stem).strip()
    if category_rules.use_episode_naming(category, season, episode):
        new_name = f"{safe_title} ({year or 'Unknown'}) S{int(season or 1):02d}E{int(episode or 1):02d}"
    else:
        new_name = f"{safe_title} ({year or 'Unknown'})"
    return {
        "title": safe_title,
        "year": int(year) if year else None,
        "season": int(season) if season else None,
        "episode": int(episode) if episode else None,
        "category": category,
        "new_name": new_name,
        "confidence": 0.95,
        "source": "ai",
    }


async def recognize_names(file_names: List[str]) -> List[Dict[str, Any]]:
    """批量识别文件名。AI 配置齐全且调用成功用 AI，否则/失败用正则。"""
    cfg = get_ai_config()
    results: List[Dict[str, Any]] = []
    use_ai = bool(cfg.get("api_url") and cfg.get("api_key") and cfg.get("model"))

    if use_ai:
        try:
            listing = "\n".join(f"{i+1}. {n}" for i, n in enumerate(file_names))
            content = await _call_llm(cfg["api_url"], cfg["api_key"], cfg["model"], listing)
            arr = _extract_json(content)
            if isinstance(arr, list):
                by_index = {}
                for item in arr:
                    try:
                        by_index[int(item.get("index")) - 1] = item
                    except (TypeError, ValueError):
                        continue
                for i, name in enumerate(file_names):
                    fb = regex_parse(name)
                    item = by_index.get(i)
                    results.append(_merge_llm_result(item, fb, name) if item else fb)
                return results
        except Exception as e:
            logger.warning(f"AI 识别失败，回退正则: {e}")

    for name in file_names:
        results.append(regex_parse(name))
    return results


def get_ai_config() -> Dict[str, str]:
    return {
        "api_url": SettingsModel.get("ai_api_url", ""),
        "api_key": SettingsModel.get("ai_api_key", ""),
        "model": SettingsModel.get("ai_model", ""),
    }


async def list_models() -> List[str]:
    """从 /v1/models 拉取可用模型列表（OpenAI 兼容）。"""
    cfg = get_ai_config()
    if not cfg.get("api_url") or not cfg.get("api_key"):
        raise RuntimeError("请先填写 API URL 和 API Key")
    url = cfg["api_url"].rstrip("/")
    if not url.endswith("/models"):
        url = url + "/models" if url.endswith("/v1") else url.rsplit("/v1", 1)[0] + "/v1/models"
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(url, headers={"Authorization": f"Bearer {cfg['api_key']}"})
        resp.raise_for_status()
        data = resp.json()
    items = data.get("data") or []
    return [m.get("id") for m in items if m.get("id")]


async def test_connection() -> Dict[str, Any]:
    """测试 AI 连通性：发一条普通对话，确认能正常回复（不注入识别用的 system prompt）。"""
    cfg = get_ai_config()
    if not cfg.get("api_url") or not cfg.get("api_key") or not cfg.get("model"):
        return {"success": False, "message": "请先完整填写 API URL / API Key / 模型"}
    try:
        reply = await _call_llm(cfg["api_url"], cfg["api_key"], cfg["model"],
                                "回复两个字：正常", timeout=30, system="你是一个助手，简短回答用户问题。")
        return {"success": True, "message": f"连接正常，模型回复: {reply.strip()[:50]}"}
    except Exception as e:
        return {"success": False, "message": f"连接失败: {e}"}
