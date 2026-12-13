"""磁力补集内容门：纯函数，无网络、无数据库。

三道门用同一套规则：
    Gate1 check_candidate() —— 提交 115 云下载前，校验盘搜标题 + 磁力 dn
    Gate2 check_file()      —— 下载完成后，校验真实文件名与大小
    Gate3                  —— 分享前再跑一次 check_file + 任务层预审（task_service._probe_audit）

设计原则（用户硬约束：绝不把成人内容建成分享）：
    1. 集号只认**强标记**（S01E198 / E198 / EP198 / 第198话|話|集），
       裸数字不认 —— 防 AV 番号（如 SSIS-198）的数字碰撞。
    2. 成人词表命中即拒，不看来源（plugin:nyaa 也不豁免）。
    3. 标题 token 必须命中作品名（可带别名），否则拒。
    4. 拿不准一律拒 —— 误拒只是少补一集，误放行可能封号。
"""
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import unquote

# 允许的视频扩展名（出现其它打包/镜像格式直接拒）
VIDEO_EXT_OK = (".mp4", ".mkv", ".ts", ".m2ts", ".mov", ".avi", ".wmv", ".flv", ".webm")
BAD_EXT = (".iso", ".rar", ".zip", ".7z", ".exe", ".apk", ".msi", ".jpg", ".jpeg", ".png", ".gif", ".txt", ".pdf")

# 下载文件大小合理区间（字节）。未知（0）放行，由 Gate2 实测。
MIN_FILE_SIZE = 80 * 1024 * 1024        # 80 MiB
MAX_FILE_SIZE = 8 * 1024 * 1024 * 1024  # 8 GiB

# ---- 成人/违规词表（中英文，含常见厂牌） ----
_ADULT_WORDS = [
    # 中文
    "成人", "无码", "無碼", "有码", "有碼", "流出", "女优", "女優", "里番", "裡番",
    "三级", "三級", "麻豆", "果冻传媒", "果凍傳媒", "蜜桃传媒", "天美传媒", "星空传媒",
    "一本道", "加勒比", "东京热", "東京熱", "福利姬", "自慰", "偷拍", "探花", "外围",
    "约炮", "約炮", "国产自拍", "國產自拍", "成人影片", "成人视频", "色情", "情色",
    "无修正", "無修正", "援交", "裸聊", "不雅", "淫", "嫖", "做爱", "做愛",
    # 英文 / 厂牌
    "porn", "xxx", "nsfw", "jav", "hentai", "uncensored", "onlyfans", "fansly",
    "fc2-ppv", "fc2ppv", "heyzo", "tokyo-hot", "javbus", "javdb", "caribbean",
    "1pondo", "pacopacomama", "10musume", "avgle", "missav", "supjav",
    "swag", "jvid", "madou", "麻豆传媒",
]

# 番号正则（通用）：两到六个大写字母 + 3~5 位数字，如 SSIS-198
# 排除常见编码/画质标签，避免 AVC-1080 之类误杀
_ADULT_CODE_RE = re.compile(r"\b([A-Z]{2,6})[-_ ](\d{3,5})(?![0-9])")
_ADULT_CODE_EXCEPT_PREFIX = {
    "AVC", "HEVC", "H264", "H265", "X264", "X265", "BD", "UHD", "WEB", "HDR",
    "DV", "HDTV", "REMUX", "BLURAY", "MP4", "MKV", "TS", "AAC", "AC3", "DDP",
    "DTS", "ATMOS", "SDR", "HFR", "FPS", "GB", "MB", "KB", "TB",
    # 画质/分辨率前缀
    "HD", "FHD", "QHD", "WEBRIP", "WEBRIP", "BDRIP", "HDRIP",
    # 集号前缀不是番号（EP198 是合法集号写法）
    "EP",
}
# 分辨率/帧率等数字，紧跟在这些数字后的「-1080」不算番号
_ADULT_CODE_EXCEPT_NUMBERS = {
    480, 540, 576, 720, 1080, 1088, 1440, 2160, 4320, 60, 120, 240,
}
_FC2_RE = re.compile(r"\bfc2[-_ ]?ppv\b|\bfc2[-_ ]?\d{6,7}\b", re.I)

# ---- 集号强标记 ----
_EP_SXXEXX = re.compile(r"[Ss](\d{1,2})\s*[Ee]\s*(\d{1,4})(?!\d)")
_EP_E = re.compile(r"(?<![A-Za-z0-9])[Ee][Pp]?\s*[.\-_ ]?(\d{1,4})(?!\d)")
_EP_CN = re.compile(r"第\s*(\d{1,4})\s*[集话話期]")
_EP_UPDATE = re.compile(r"(?:更新至|更新到)\s*第?\s*(\d{1,4})\s*[集话話期]")
_EP_RANGE = re.compile(r"(?<!\d)(\d{1,4})\s*[-－~～]\s*(\d{1,4})\s*[集话話期]")
_PACK_HINT_RE = re.compile(r"全集|合集|完结|完结篇|全剧|完整版|batch|complete", re.I)

# 裸数字（弱匹配用）：- 198 / _198 / [198] / (1080p) 里的 1080
_BARE_NUM_RE = re.compile(r"(?<![A-Za-z0-9])(\d{1,4})(?![0-9])")
# 裸数字里要排除的分辨率/帧率/年份等噪声
_BARE_NOISE = {
    480, 540, 576, 720, 1080, 1088, 1440, 2160, 4320,
    24, 25, 30, 50, 60, 120, 240,
}
# 弱匹配的最小集号：1-9 集裸数字太容易撞（4K 的 4、季号 1），一律不作弱匹配
_WEAK_MIN_EPISODE = 10
# 弱匹配时紧跟这些字符的数字视为画质/编码标记（4K / 1080P / 60FPS）
_BARE_QUALITY_SUFFIX = re.compile(r"^\s*(?:[KkPpIi]\b|FPS|fps)")

_MAGNET_DN_RE = re.compile(r"[?&]dn=([^&]+)", re.I)


def _lower(text: str) -> str:
    """统一小写 + 全角转半角，避免全角数字/括号漏判。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text))
    return s.lower()


def magnet_display_name(magnet: str) -> str:
    """从磁力链接的 dn= 参数取显示名（已 URL 解码）。"""
    m = _MAGNET_DN_RE.search(magnet or "")
    if not m:
        return ""
    try:
        return unquote(m.group(1)).replace("+", " ")
    except Exception:
        return ""


def parse_episode_strict(text: str) -> Dict[str, Any]:
    """从文本解析集号，只认强标记。

    :return: {
        "singles": [明确单集号...],
        "ranges": [(lo, hi), ...],     # 「1-200集」区间
        "updates": [更新至 N, ...],    # 「更新至 N 集」视为 1..N 区间
        "pack": bool,                  # 是否带全集/合集等整包提示
    }
    裸数字（如「- 202」）一律不认 —— 防 AV 番号数字碰撞。
    """
    s = text or ""
    out: Dict[str, Any] = {"singles": [], "ranges": [], "updates": [], "pack": False}
    if not s:
        return out
    n = unicodedata.normalize("NFKC", s)

    for m in _EP_SXXEXX.finditer(n):
        ep = int(m.group(2))
        if 0 < ep < 10000:
            out["singles"].append(ep)
    for m in _EP_E.finditer(n):
        ep = int(m.group(1))
        if 0 < ep < 10000:
            out["singles"].append(ep)
    for m in _EP_CN.finditer(n):
        ep = int(m.group(1))
        if 0 < ep < 10000:
            out["singles"].append(ep)
    for m in _EP_UPDATE.finditer(n):
        ep = int(m.group(1))
        if 0 < ep < 10000:
            out["updates"].append(ep)
    for m in _EP_RANGE.finditer(n):
        lo, hi = int(m.group(1)), int(m.group(2))
        if 0 < lo < hi < 10000:
            out["ranges"].append((lo, hi))
    out["pack"] = bool(_PACK_HINT_RE.search(n))
    out["singles"] = sorted(set(out["singles"]))
    out["updates"] = sorted(set(out["updates"]))
    out["ranges"] = sorted(set(out["ranges"]))
    return out


def episode_matches(parsed: Dict[str, Any], target: int, allow_pack: bool = False) -> Dict[str, Any]:
    """解析结果是否明确指向目标集。

    :return: {"hit": bool, "reason": str, "is_pack": bool}
    """
    t = int(target or 0)
    if t <= 0:
        return {"hit": False, "reason": "目标集号无效", "is_pack": False}
    singles = parsed.get("singles") or []
    if singles and t in singles:
        return {"hit": True, "reason": "", "is_pack": False}
    if singles and t not in singles:
        # 明确标了别的集号 → 不是目标集（合集可能同时标范围，但单值冲突时以范围为准）
        ranges = parsed.get("ranges") or []
        updates = parsed.get("updates") or []
        if not any(lo <= t <= hi for lo, hi in ranges) and not any(t <= u for u in updates):
            return {"hit": False, "reason": f"标题集号 {singles} 不含第 {t} 集", "is_pack": False}
    for lo, hi in (parsed.get("ranges") or []):
        if lo <= t <= hi:
            is_pack = True
            if not allow_pack:
                return {"hit": False, "reason": f"区间包 {lo}-{hi}（未开启合集）", "is_pack": True}
            return {"hit": True, "reason": "", "is_pack": is_pack}
    for u in (parsed.get("updates") or []):
        if t <= u:
            if not allow_pack:
                return {"hit": False, "reason": f"更新至 {u} 集（未开启合集）", "is_pack": True}
            return {"hit": True, "reason": "", "is_pack": True}
    if parsed.get("pack"):
        if not allow_pack:
            return {"hit": False, "reason": "整包资源（未开启合集）", "is_pack": True}
        # 整包但没标集号：提交前无法确认是否含目标集 → 仍然拒（下载后才知道）
        return {"hit": False, "reason": "整包未标集号，无法确认含目标集", "is_pack": True}
    return {"hit": False, "reason": f"标题未标出第 {t} 集", "is_pack": False}


def parse_bare_episode(text: str) -> List[int]:
    """裸数字弱匹配：只返回「像集号」的裸数字。

    这是**降级通道**，仅在强标记完全缺失时使用；调用方须同时满足：
    成人词门通过 + 标题门通过 + 目标集号 ≥ _WEAK_MIN_EPISODE
    + 裸数字里**唯一**一个等于目标集号（数字多样性 check）。
    实测依据：nyaa 源单集标题形态 `A Record of ... - 198 (1080p)`，
    集号就是裸数字，不使用弱匹配则永远搜不到第 198 集。
    """
    n = unicodedata.normalize("NFKC", text or "")
    if not n:
        return []
    out: List[int] = []
    for m in _BARE_NUM_RE.finditer(n):
        v = int(m.group(1))
        if v in _BARE_NOISE or 1900 <= v <= 2100:
            continue
        # 4K / 1080P / 60FPS 之类的画质标记排除
        suffix = n[m.end():m.end() + 4]
        if _BARE_QUALITY_SUFFIX.match(suffix):
            continue
        # 分组序号 / 方括号标签：`1[FSP DN]`、`[2026]`、`(1080p)` 里的数字
        prev = n[max(0, m.start() - 1):m.start()]
        nxt = n[m.end():m.end() + 1]
        if nxt in ("[", "(", "]", ")"):
            continue
        # 开头的纯序号（如 `1 ` / `01.` 打头）
        if not prev.strip() and m.start() <= 2 and m.end() < len(n) and n[m.end()] in " .[_(":
            continue
        out.append(v)
    return out


def episode_matches_weak(parsed: Dict[str, Any], bare: List[int],
                         target: int) -> Dict[str, Any]:
    """强标记缺失时的弱匹配：裸数字里唯一命中目标集才算过。"""
    t = int(target or 0)
    if t < _WEAK_MIN_EPISODE:
        return {"hit": False, "reason": f"第 {t} 集号码太小，不接受裸数字弱匹配", "is_pack": False}
    if parsed.get("singles") or parsed.get("ranges") or parsed.get("updates"):
        return {"hit": False, "reason": "已有强集号标记，不走弱匹配", "is_pack": False}
    # 磁力 note 与 dn= 常重复同一集号（如标题里“- 198”出现两次），按去重后的**不同值**判唯一
    uniq = list(dict.fromkeys(int(x) for x in bare))
    if len(uniq) != 1:
        return {"hit": False,
                "reason": f"裸数字 [{','.join(str(x) for x in uniq[:6])}] 不唯一，无法确认集号",
                "is_pack": False}
    if uniq[0] != t:
        return {"hit": False, "reason": f"裸数字 {uniq[0]} 不是第 {t} 集", "is_pack": False}
    return {"hit": True, "reason": "", "is_pack": False, "weak": True}


def adult_hits(text: str) -> List[str]:
    """返回命中的成人/违规词（空列表表示未命中）。"""
    low = _lower(text)
    if not low:
        return []
    hits: List[str] = []
    for w in _ADULT_WORDS:
        wl = w.lower()
        if wl and wl in low:
            hits.append(w)
    for m in _ADULT_CODE_RE.finditer(text or ""):
        prefix = m.group(1).upper()
        num = int(m.group(2))
        if prefix in _ADULT_CODE_EXCEPT_PREFIX or num in _ADULT_CODE_EXCEPT_NUMBERS:
            continue
        hits.append(m.group(0))
    if _FC2_RE.search(text or ""):
        hits.append("FC2-PPV")
    # 去重保序
    seen = set()
    out = []
    for h in hits:
        if h.lower() not in seen:
            seen.add(h.lower())
            out.append(h)
    return out


def title_tokens(title: str) -> List[str]:
    """作品名匹配词（与 drama_service._title_tokens 同逻辑，独立一份避免耦合）。"""
    t = (title or "").strip().lower()
    if not t:
        return []
    toks = [t]
    base = re.sub(r"第[一二三四五六七八九十\d]+季", "", t)
    base = re.sub(r"[（(].*?[)）]", "", base).strip()
    if base and base != t:
        toks.append(base)
    return [x for x in dict.fromkeys(toks) if x]


def title_hit(text: str, aliases: Iterable[str]) -> bool:
    """文本是否命中任一作品名别名（任一别名至少有一个 token 命中即可）。"""
    low = _lower(text)
    if not low:
        return False
    for alias in (aliases or []):
        toks = title_tokens(alias)
        if toks and any(tok in low for tok in toks):
            return True
    return False


def _ext_check(text: str) -> Optional[str]:
    """文本里出现坏扩展名 → 返回该扩展名；出现合法视频扩展名或未知 → None。"""
    low = _lower(text)
    for ext in BAD_EXT:
        if ext in low:
            return ext
    return None


def _ctx_aliases(ctx: Dict[str, Any]) -> List[str]:
    aliases: List[str] = []
    title = str(ctx.get("title") or "").strip()
    if title:
        aliases.append(title)
    for a in (ctx.get("title_aliases") or []):
        a = str(a or "").strip()
        if a:
            aliases.append(a)
    return list(dict.fromkeys(aliases))


def check_candidate(note: str, magnet: str, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Gate1：提交 115 云下载前的校验。

    :param ctx: {"title","title_aliases","year","season","episode","allow_pack","extra_blacklist"}
    :return: {"ok": bool, "stage": "", "reason": "", "adult": [...], "episodes": {...}}
    """
    ctx = ctx or {}
    target = int(ctx.get("episode") or 0)
    allow_pack = bool(ctx.get("allow_pack"))
    aliases = _ctx_aliases(ctx)
    dn = magnet_display_name(magnet)
    blob = f"{note or ''} {dn}".strip()

    result: Dict[str, Any] = {"ok": False, "stage": "", "reason": "",
                              "adult": [], "episodes": {}}

    # 1. 成人/违规词（含用户追加黑名单）
    hits = adult_hits(blob)
    for w in (ctx.get("extra_blacklist") or []):
        w = str(w or "").strip()
        if w and w.lower() in _lower(blob):
            hits.append(w)
    if hits:
        result.update(stage="adult", reason=f"命中成人/违规词：{'、'.join(hits[:5])}", adult=hits)
        return result

    # 2. 标题必须命中作品名
    if aliases and not title_hit(blob, aliases):
        result.update(stage="title", reason="标题未命中作品名")
        return result

    # 3. 集号强标记；强标记缺失时退到裸数字弱匹配（成人词/标题门已过）
    parsed = parse_episode_strict(blob)
    ep = episode_matches(parsed, target, allow_pack=allow_pack)
    if not ep["hit"]:
        weak = episode_matches_weak(parsed, parse_bare_episode(blob), target)
        if weak["hit"]:
            ep = weak
        else:
            result["episodes"] = parsed
            result.update(stage="episode", reason=f"{ep['reason']}；{weak['reason']}")
            return result
    result["episodes"] = parsed

    # 4. 年份（标题出现年份时须落在 ±1 年；取不到不拦）
    want_year = int(ctx.get("year") or 0)
    if want_year:
        years = [int(y) for y in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", blob)]
        # 排除集号/分辨率里的数字（2026 之类不可能是集号，1080/2160 不在范围内）
        years = [y for y in years if 1900 <= y <= 2100 and y not in (1080, 2160, 720)]
        if years and not any(abs(y - want_year) <= 1 for y in years):
            result.update(stage="year", reason=f"标题年份 {years} 与作品年份 {want_year} 不符")
            return result

    # 5. 扩展名
    bad = _ext_check(blob)
    if bad:
        result.update(stage="ext", reason=f"含非视频格式 {bad}")
        return result

    result.update(ok=True, stage="", reason="", is_pack=bool(ep.get("is_pack")))
    return result


def check_file(name: str, size: int, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Gate2/3：下载完成后的真实文件校验。

    标题命中允许用「磁力标题」兜底（115 常把文件重命名成简短形式），
    但文件名里一旦出现**冲突**的集号，直接拒。
    """
    ctx = ctx or {}
    target = int(ctx.get("episode") or 0)
    aliases = _ctx_aliases(ctx)
    note = str(ctx.get("source_note") or "")
    result: Dict[str, Any] = {"ok": False, "stage": "", "reason": ""}

    hits = adult_hits(name)
    for w in (ctx.get("extra_blacklist") or []):
        w = str(w or "").strip()
        if w and w.lower() in _lower(name):
            hits.append(w)
    if hits:
        result.update(stage="adult", reason=f"文件名命中成人/违规词：{'、'.join(hits[:5])}")
        return result

    if not name:
        result.update(stage="name", reason="文件名为空")
        return result

    low_ext_ok = any(name.lower().endswith(ext) for ext in VIDEO_EXT_OK)
    if not low_ext_ok:
        result.update(stage="ext", reason=f"不是允许的视频格式：{name[-10:]}")
        return result

    try:
        sz = int(size or 0)
    except (TypeError, ValueError):
        sz = 0
    if sz and (sz < MIN_FILE_SIZE or sz > MAX_FILE_SIZE):
        result.update(stage="size", reason=f"文件大小 {sz} 超出合理区间")
        return result

    # 标题命中：文件名或原始磁力标题任一命中
    if aliases and not (title_hit(name, aliases) or title_hit(note, aliases)):
        result.update(stage="title", reason="文件名与磁力标题都未命中作品名")
        return result

    parsed = parse_episode_strict(name)
    if parsed.get("singles") or parsed.get("ranges") or parsed.get("updates"):
        ep = episode_matches(parsed, target, allow_pack=True)
        if not ep["hit"]:
            result.update(stage="episode", reason=f"文件名集号与第 {target} 集不符")
            return result
    else:
        # 文件名没有集号：先试裸数字弱匹配，再退回磁力标题（Gate1 已校验过）
        weak = episode_matches_weak(parsed, parse_bare_episode(name), target)
        if not weak["hit"]:
            note_ep = episode_matches(parse_episode_strict(note), target, allow_pack=True)
            if not note_ep["hit"] and not episode_matches_weak(
                    parse_episode_strict(note), parse_bare_episode(note), target)["hit"]:
                result.update(stage="episode",
                              reason=f"文件名未标集号，且磁力标题未确认第 {target} 集")
                return result

    result.update(ok=True)
    return result
