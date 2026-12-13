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
import asyncio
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
    # S01E01 / s1e1（允许出现在文件名开头，如 "S01E06.mkv"；也允许 `(S01E01)` 包着）
    # 集号允许 4 位：长篇动画常见 `S22E1089`（海贼王/柯南 1000+ 集），
    # 限 1~3 位会截成 E108、E112 入库（实测海贼王整包分享集号全错位）。
    (re.compile(r"(?:^|[\.\s_\-\[\(（【])S(\d{1,2})E(\d{1,4})[\.\s_\-\]\)）】]?", re.I), "se"),
    (re.compile(r"(?:^|[\.\s_\-\[\(（【])S(\d{1,2})\.?E(\d{1,4})", re.I), "se"),
    # EP01 / E01
    (re.compile(r"(?:^|[\.\s_\-\[\(（【])(?:EP?)(\d{1,4})[\.\s_\-\]\)）】]?", re.I), "ep"),
    # 第X季第Y集 / 第Y集（综艺用「期」，纪录片也用「集」）
    (re.compile(r"第\s*(\d{1,2})\s*季.*?第\s*(\d{1,4})\s*[集话話期]"), "cn_se"),
    (re.compile(r"第\s*(\d{1,4})\s*[集话話期]"), "cn_ep"),
    (re.compile(r"(\d{1,2})x(\d{1,3})[\.\s\-]", re.I), "x_se"),
]
_YEAR_RE = re.compile(r"[\.\(\uFF08\s\[]((?:19|20)\d{2})[\.\)\uFF09\s\]]?")
_TITLE_NOISE = re.compile(
    r"[\.\s_\-\[](?:4K|2160p|1080[pi]|720[pi]|480[pi]|60fps|SDR|HDR|BluRay|BDRip|WEB-?DL|WEB\s*REPACK|REPACK|"
    r"HDTV|DVDRip|REMUX|Ultra\s*HD|UHD|原盘|洗码|DoVi|H\.?26[45]|HEVC|AVC|x26[45]|"
    r"AAC|FLAC|DTS(?:-HD)?(?:\s*\.?MA)?|TrueHD|Atmos|DDP?5?\.?1|10\s*bit|HDR(?:10\+)?|"
    r"CAMRip|HDCAM|HDTS|DVTS|TELESYNC|WORKPRINT|SCREENER)"
    r"[\.\s_\-\]]*",
    re.I,
)
# 尾部残留技术标记（循环剥离，处理 "... 2160p 10bit HDR" 这类连续情况）
_NOISE_TAIL = re.compile(
    r"\s*(?:4K|2160p|1080[pi]|720[pi]|480[pi]|60fps|BluRay|BDRip|WEB-?DL|WEB\s*REPACK|REPACK|"
    r"HDTV|DVDRip|WEBRip|REMUX|Ultra\s*HD|UHD|原盘|洗码|DoVi|H\.?26[45]|HEVC|AVC|"
    r"x26[45]|AAC|FLAC|DTS(?:-HD)?(?:\s*\.?MA)?|TrueHD|Atmos|DDP?5?\.?1|10\s*bit|"
    r"HDR(?:10\+)?|CAMRip|HDCAM|HDTS|DVTS|TELESYNC|WORKPRINT|SCREENER|CAM|TELE|TS|"
    r"国粤双语|国语|国配|简繁|特效字幕|内嵌|无水印|无广告)\s*$",
    re.I,
)
_EMPTY_BRACKETS = re.compile(r"[\(\[]\s*[\)\]]")
# 文件名里自带的 TMDB 身份标注：`(tmdbid=106449)` / `{tmdb-60192}` / `[tmdb=60192]`。
# 盘搜资源常把 tmdb id 写进文件名，这是比标题匹配可靠得多的身份依据；
# 但此前没解析，`(tmdbid=106449)` 反被当成标题的一部分，导致 TMDB 刮削匹配失败。
_TMDB_ID_RE = re.compile(
    r"[\(\{\[（【]?\s*tmdb(?:[\s_\-]?id)?\s*[=:：\-]?\s*(\d{1,9})\s*[\)\}\]）】]?",
    re.I,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 纯播出日期串（`2025.06.28` / `2025-06-28` / `20250628` / `2025 06 28`）。
# 综艺/直播资源常把播出日期拼在标题前，必须剥掉再识别；只认「年-月-日」三段
# （月 1-12、日 1-31）且前后不紧邻数字 —— 《银翼杀手 2049》《2001太空漫游》
# 这类片名里的数字不会被误剥。
_DATE_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}[\.\-_ ]?(?:1[0-2]|0?[1-9])[\.\-_ ]?"
    r"(?:3[01]|[12]\d|0?[1-9])(?!\d)")
# 纯季目录名（分享里常见 `海贼王1999/S01/001.mkv` 这种结构）：
# 遇到它说明文件名里的数字是集号，父目录也不是片名。
# `Season 09（更新中）` 这类带后缀的也要算季目录 —— 否则兜底成剧名
# （实测非正式会谈整包分享入库两集名字叫「Season 09（更新中）」）。
_SEASON_DIR_RE = re.compile(
    r"(?:s\d{1,2}|season(?:\s*\d{1,2}(?:\.\d+)?)?|第\s*\d{1,2}\s*季|specials?)"
    r"(?:\s*[\.\-—（(].*)?$", re.I)
# 发布规格目录名（`GANTZ 2004 S01 BluRay REMUX 1080i AVC DTS-HD MA 2.0`）：
# 这类目录是 release 文件夹，不是片名，识别时跳过它往上一层找。
_TECH_DIR_RE = re.compile(
    r"(?i)(?:^|[\.\s_\-\[\]()])(?:2160[pi]|1080[pi]|720[pi]|480[pi]|4k|uhd|bluray|bdrip|"
    r"web-?dl|webrip|remux|hevc|avc|x26[45]|10bit|hdr|dovi|dts|truehd|atmos|ddp?5?\.1|"
    r"60fps)(?:[\.\s_\-\[\]()]|$)")
# 分部/期号占位块：`[P20]`、`[P08]`、`[E01]`、`[Part2]`、`[S13P15A]`。盘搜综艺分享
# 常把上部/下部编号写在方括号里，不是片名（实测 [P20]第8期… 入库 100+ 条
# 各自成「P20」「P21」…作品；[P08] 还被 TMDB 匹配到《凶銃ルガーP08》）。
_PLACEHOLDER_BLOCK_RE = re.compile(
    r"^(?:(?:p|e|ep|part)\s*\d{1,3}|s\d{1,2}p\d{1,3}[a-z]?|\d{1,3}[a-z]?)$", re.I)
# 「合集 1-4」「1-4集」这类多集合包文件名：一个视频文件装多集，
# 集号取区间起点（入库为一个条目，播放时能听/看到开头几集），
# 标题截到「合集」之前 —— 否则整串 `｜ 集名1 & 集名2 & ...` 会被当成片名，
# 实测熊出没整包分享生成 13 部名字一长串的假「电影」。
_EP_RANGE_RE = re.compile(
    r"[\.\s_\-｜|]*(?:合集|全集)?\s*(\d{1,4})\s*[-~—至到]\s*(\d{1,4})\s*[集话話]?")
# 发布信息类中文关键词（出现在方括号里说明是字幕组/压制信息，不是片名）
_RELEASE_CN_RE = re.compile(
    r"简繁|特效|字幕|内嵌|中字|压制|修复|收藏版|版本|字幕组|国语|粤语|配音|"
    r"无水印|无广告|蓝光|高清|片源|碟片|合集|打包|重制|加长版|原盘|洗码|修正|外挂"
)


def _is_placeholder_title(t: str) -> bool:
    """标题是否是季号/分部号占位（`Season 02` / `P20` / `S13P15A` / `第3季`）。

    这些不是作品名，出现在标题位置说明真实片名不在这段文本里，
    应继续往父目录链上层找。
    """
    s = (t or "").strip()
    if not s:
        return True
    if _PLACEHOLDER_BLOCK_RE.match(s):
        return True
    if _SEASON_DIR_RE.match(s):
        return True
    return False


def pick_work_dir(names: List[str]) -> str:
    """从「父目录名链（近→远）」里找第一个能当作品名的目录。

    - 跳过季目录（`Season 02` / `S01` / `第3季`）
    - 跳过发布规格目录（`GANTZ 2004 S01 BluRay REMUX 1080i AVC DTS-HD MA 2.0`）
    - 跳过占位目录（`P20` / `S13P15A`）
    - 跳过清洗后为空或纯数字的目录

    找不到返回空串。盘搜探查要按此从最近一层往上爬：
    实测 `非正式会谈/Season 09（更新中）/[P20]第8期….mp4` 与
    `杀戮都市 (2004)/GANTZ 2004 S01 BluRay REMUX…/S01E01 ….mkv`
    必须爬到第二层才拿到真片名。
    """
    for raw in names or []:
        n = (raw or "").strip()
        if not n:
            continue
        if _SEASON_DIR_RE.match(n) or _TECH_DIR_RE.search(n):
            continue
        c = _clean_title(n)
        if not c or re.fullmatch(r"\d+", c):
            continue
        if _is_placeholder_title(c):
            continue
        return n
    return ""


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
        # 尾部方括号没闭合：把括号内剩余内容也当成一个块。
        # 否则截断名 `...[Dolby Vision HDR10 DTS-HDMA 5.1.iso` 剥完反而剩下
        # "Dolby Vision ..." 当标题，已闭合块里的真正片名被丢掉
        # （实测 id=614 以「Dolby Vision 10」入库，真实片名是天书奇谭）。
        blocks.append(text[start + 1:])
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
        # 纯编号块（[P20]/[E01]/[Part2]/[S13P15A]）是分部/期号，不是片名
        if _PLACEHOLDER_BLOCK_RE.match(head):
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
    # 剥纯播出日期串（`2025.06.28-加餐` / `2025-06-28`）：
    # 综艺/直播资源常把播出日期拼在标题前，不剥会入库成「2025 06 28-加餐」。
    t = _DATE_RE.sub(" ", t)
    # 去技术标记、去季集标记、分隔符转空格
    t = _TITLE_NOISE.sub(" ", t)
    t = re.sub(
        r"[\.\s_\-\[]*(?:S\d{1,2}E?\d{0,4}|EP?\d{1,4}|第\d{1,2}季|第\d{1,4}[集话話期])[\.\s_\-\]]*",
        " ", t, flags=re.I)
    # 上下期标注（`第2期（上）` 剥掉期号后剩「（上）」）：是分段标记不是片名
    t = re.sub(r"\s*[（(]\s*[上中下]\s*[)）]", " ", t)
    # 分类前缀（`动画 ｜ 熊出没…` / `电视剧 | 某剧`）：盘搜/分享常把分类词拼在片名前，
    # 不清掉会让 TMDB 按「动画 ｜ 熊出没之环球大冒险」匹配失败。
    t = re.sub(
        r"^\s*(?:动画片?|电视剧?|电影|综艺|纪录片|动漫)\s*[｜|丨]\s*", "", t)
    # 粘连画质前缀（`4KDV｜狮城山海` / `4KHDR｜…` / `4K60FPS｜…`）：`4KDV` 被 _TITLE_NOISE
    # 的 `4K` 剥离后剩「DV｜狮城山海」，DV 不在技术词里 → 进 TMDB 匹配失败。
    t = re.sub(
        r"^\s*\d?K\s*(?:DV|HDR(?:10\+)?|60FPS|120FPS|SDR|HDR)\s*[｜|丨]\s*", "", t, flags=re.I)
    # 剥「（更新中）」这类连载状态标注（`Season 09（更新中）` 兜底成剧名时）
    t = re.sub(r"\s*[（(]\s*更新中\s*[)）]", " ", t)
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
    # 去分辨率写法（1920x1080 / 1280×720）：不是标题，留着会污染 TMDB 匹配
    t = re.sub(r"\b\d{3,4}\s*[xX×]\s*\d{3,4}\b", " ", t)
    # 剥画质方括号标签【4K HDR】、花括号元信息 {tmdb-60192}
    t = re.sub(r"【[^】]*】", " ", t)
    t = re.sub(r"\{[^}]*\}", " ", t)
    # 剥未闭合的画质标签残片（如 "【4K DV"——技术边界截断后剩下的半个标签）。
    # 只剥含画质/技术词的残片，避免误伤 "【导演剪辑版】" 这类中文说明。
    t = re.sub(
        r"[【\[]\s*(?:\d{3,4}[pi]|4K|UHD|BluRay|BDRip|WEB-?DL|WEBRip|HDTV|REMUX|"
        r"HEVC|AVC|x26[45]|10\s*bit|DoVi|HDR|DV|AAC|FLAC|Atmos|DTS)[^\]】]*",
        " ", t, flags=re.I)
    # 剥纯播出日期串（`2025.06.28-加餐` / `20250627.第1期` / `2025-06-28`）：
    # 综艺/直播资源常把播出日期拼在标题前，不剥会入库成「2025 06 28-加餐」。
    t = _DATE_RE.sub(" ", t)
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
    # 日期串在季集/年份识别**之前**剥离：`20250627.第1期` 里的 2025 会被
    # 季集正则截成 E2025（集号错到 2025），`2025.06.28-加餐` 的标题也带数字残片。
    stem = _DATE_RE.sub(" ", stem)

    # 文件名自带 TMDB 标注（`(tmdbid=106449)` / `{tmdb-60192}`）→ 直接取 id，
    # 并从待清洗的串里剥掉这段：不剥的话它会粘进标题，让 TMDB 标题匹配失败。
    tmdb_id = ""
    tm = _TMDB_ID_RE.search(stem)
    if tm:
        tmdb_id = tm.group(1)
        stem = (stem[:tm.start()] + " " + stem[tm.end():]).strip()

    season = episode = None
    # 季号是不是文件名显式写出来的（S05 / 第2季）。`第8期` / `E08` 只给集号时
    # 这里的 season=1 是默认值，不能拿它盖掉父目录链里的真实季号
    # （实测非正式会谈 11 个 Season 目录的「第8期」全进 S01，集号互相覆盖）。
    season_explicit = False
    ep_cut = -1
    for pat, kind in _TV_PATTERNS:
        m = pat.search(stem)
        if m:
            # 「1920x1080」里的 20x108 不是季集：只有 x_se 模式前面会直接粘数字
            # （其余模式要求前缀分隔符或行首，`2019.S01E01` 的 `.` 前面是数字但合法）。
            if kind == "x_se" and m.start() > 0 and stem[m.start() - 1].isdigit():
                continue
            ep_cut = m.start()
            if kind == "se":
                season, episode = int(m.group(1)), int(m.group(2))
            elif kind == "x_se":
                season, episode = int(m.group(1)), int(m.group(2))
            elif kind == "cn_se":
                season, episode = int(m.group(1)), int(m.group(2))
            elif kind == "ep" and season is None:
                episode = int(m.group(1))
                season = 1
                season_explicit = False
            elif kind == "cn_ep" and episode is None:
                episode = int(m.group(1))
                season = season or 1
                season_explicit = season_explicit or False
            if kind in ("se", "x_se", "cn_se"):
                season_explicit = True
            break

    # 「合集 1-4」多集合包：季集正则匹配不到时用它兜底，集号取区间起点。
    # 匹配位置同时作为标题截断点，避免 `｜ 集名1 & 集名2 …` 被当成片名。
    if episode is None:
        rm = _EP_RANGE_RE.search(stem)
        if rm:
            episode = int(rm.group(1))
            season = season or 1
            ep_cut = rm.start()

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
    # 季集标记之后是「集名」而不是作品名：`凡人修仙传 - S01E01 - 风起天南1：七玄门`
    # 里的「风起天南1：七玄门」是单集标题，保留会把每集识别成一部新作品（TMDB 搜不到）。
    # 只在标记**前面**确实有片名时才截（`[S01E01] 凡人修仙传` 这类标记在前的不能截）。
    if ep_cut > 0:
        head = _clean_title(stem[:ep_cut], year)
        if head:
            rest, blocks = _split_bracket_blocks(stem[:ep_cut])
    elif ep_cut == 0:
        # 文件名以季集标记开头：`S01E01 新的一天来临了.mkv` 后面是**单集标题**，
        # 不是作品名，不能再参与标题清洗（否则每集变成一部独立作品，实测一个分享
        # 生成 13 部以单集名命名的假剧）。
        # 例外：标记被方括号/圆括号包着（`[S01E01] 凡人修仙传`）时后面通常是片名。
        wrap = re.match(
            r"[\[\(（【]\s*S\d{1,2}E\d{1,4}\s*[\]\)）】]", stem, re.I)
        rest, blocks = (stem[wrap.end():], []) if wrap else ("", [])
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

    # 占位标题（`Season 02` / `P20` / `S13P15A` / `[P08]…`）：不是作品名。
    # 兜底目录名也是占位时不能再硬凑，标记无标题由调用方跳过 ——
    # 实测「五十公里桃花坞/Season 02/S02E03.mp4」被入库成作品「Season 02」，
    # 「非正式会谈/Season 09/[P20]第8期…」入库成「P20」。
    # 纯数字标题不走这里：交给下面的集号分支（它还要看父目录决定保留还是丢弃）。
    if title and not re.fullmatch(r"\d+", title.strip()) \
            and _is_placeholder_title(title):
        title = ""

    # 文件名只有编号（`001.mkv` / `581.mkv` / `1073.mp4`）→ 是集号不是片名。
    # 不拦的话每集都会被当成一部独立作品去刮 TMDB —— 实测「海贼王1999/S01/001.mkv…」
    # 整包分享因此发起 800+ 次串行查询，把整轮盘搜扫描卡死 50 分钟。
    # 处理：父目录是季目录（S01/Season 1/第X季）→ 无标题，由调用方跳过；
    #       父目录有文字 → 用父目录当片名（海贼王1999/581.mkv → 海贼王）；
    #       无父目录 → 前导零或超四位视为集号丢弃，1899/1917/2001 这类真片名保留。
    if title and re.fullmatch(r"\d+", title.strip()):
        num = title.strip()
        pdir = (fallback_title or "").strip()
        cand = _clean_title(pdir, year) if pdir else ""
        if pdir and not _SEASON_DIR_RE.match(pdir) and cand \
                and not re.fullmatch(r"\d+", cand.strip()):
            title = cand
        elif not pdir and not num.startswith("0") and len(num) <= 4:
            pass
        else:
            title = ""
    # 标题只剩 4 位年份形态（19xx/20xx）→ 无效标题。
    # 这类是「年份被当成片名」的垃圾：`2019 (2019)` / `2026 (2012)` /
    # `2016.S01E30`（无显式年份，year 可能为 None）。不拦的话会去 TMDB 搜到一部
    # 恰好同名的冷门片，海报/剧情全对不上（实测 2016 被绑成 2010 年某片）。
    # 按用户口径「宁愿不要纯数字片也不凑数量」：只要是 19xx/20xx 形态的纯数字
    # 标题就丢弃（1883/17/29 不在年份区间，保留）。
    # 代价：真·以年份命名的片（《1921》《1917》《2046》）若裸文件名不带年份或
    # tmdb 标注会被跳过——加年份或 (tmdbid=xxx) 标注即可正常入库。
    if title and re.fullmatch(r"(?:19|20)\d{2}", title.strip()):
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
        "season_explicit": season_explicit,
        "stem": stem,
        "tmdb_id": tmdb_id,
    }


def build_new_name(title: str, year: Any, category: str,
                   season: Any = None, episode: Any = None) -> str:
    """按分类拼规范文件名（Title (Year) [SxxExx]）。

    识别结果里的 new_name 必须在 TMDB 补出年份/中文名后重算，
    否则会残留 "(Unknown)"。
    """
    safe_title = re.sub(r'[\\/:*?"<>|]', " ", str(title or "")).strip()
    if category_rules.use_episode_naming(category, season, episode):
        return f"{safe_title} ({year or 'Unknown'}) S{int(season or 1):02d}E{int(episode or 1):02d}"
    return f"{safe_title} ({year or 'Unknown'})"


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
                    timeout: float = 60.0, system: Optional[str] = None,
                    messages: Optional[List[Dict[str, str]]] = None,
                    temperature: float = 0.1) -> str:
    """调 OpenAI 兼容的 /chat/completions。

    :param messages: 传了就直接用它（多轮对话用）；不传则按 [system, user] 自造。
                     现有调用方（recognize_names / test_connection）不传此参数，行为不变。
    :param temperature: 聊天场景可调高一点（如 0.3），识别场景保持 0.1。
    """
    url = api_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions" if url.endswith("/v1") else url.rsplit("/v1", 1)[0] + "/v1/chat/completions"
    if messages is None:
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
            json={"model": model, "messages": messages, "temperature": temperature},
        )
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"]


async def call_llm_retry(messages: List[Dict[str, str]], system: Optional[str] = None,
                         temperature: float = 0.1, timeout: float = 90.0,
                         retries: int = 2, model: Optional[str] = None) -> str:
    """带退避重试的 LLM 调用（供 AI 聊天用）。

    第三方兼容接口偶发 5xx / 超时是常态，重试比直接失败体验好。
    重试间隔 1s、3s（指数退避上限 8s）。
    :param model: 指定模型；不传则用「AI 中心」里配置的默认模型（AI 助手可独立选模型）。
    """
    cfg = get_ai_config()
    use_model = (model or "").strip() or cfg.get("model") or ""
    if not (cfg.get("api_url") and cfg.get("api_key") and use_model):
        raise RuntimeError("请先在「AI 中心」里填写 API URL / API Key / 模型")
    if system:
        messages = [{"role": "system", "content": system}] + list(messages)
    last_err: Optional[Exception] = None
    for attempt in range(max(1, retries + 1)):
        try:
            return await _call_llm(cfg["api_url"], cfg["api_key"], use_model, "",
                                   timeout=timeout, messages=messages,
                                   temperature=temperature)
        except Exception as e:
            last_err = e
            if attempt >= retries:
                break
            wait = min(8, 2 ** attempt)
            logger.warning("LLM 调用失败（第 %d 次），%s 后重试: %s", attempt + 1, wait, e)
            await asyncio.sleep(wait)
    raise RuntimeError(f"AI 接口调用失败: {last_err}")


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


async def enrich_with_tmdb(info: Dict[str, Any], scrape: bool = True) -> Dict[str, Any]:
    """把 TMDB 刮削结果合并进识别结果 info（需配了 Key 且已启用）。

    合并内容：中文名替换标题、年份以 TMDB 为准、六分类按 TMDB genre 判定。
    结果挂在 info["tmdb"]，source 置 "tmdb"。
    """
    if not scrape:
        return info
    try:
        import tmdb_service
    except Exception:
        return info
    try:
        if not tmdb_service.tmdb_enabled():
            return info
        t = await tmdb_service.scrape(info.get("title") or "", info.get("year"),
                                      info.get("category"))
        if not t:
            return info
        info["title"] = t["name"]
        if t.get("year"):
            info["year"] = t["year"]
        genres = t.get("genres") or []
        if genres:
            info["category"] = category_rules.classify_by_genres(
                genres, t.get("media_type") or "movie", t["name"],
                t.get("keywords") or [])
        elif t.get("media_type"):
            info["category"] = t["media_type"]
        info["tmdb"] = t
        info["source"] = "tmdb"
        # 标题/年份/分类都被 TMDB 改过了 → 规范文件名必须重算，
        # 否则会拿旧 new_name（带 "(Unknown)"）去改名。
        info["new_name"] = build_new_name(
            info["title"], info.get("year"), info.get("category"),
            info.get("season"), info.get("episode"))
    except Exception as e:
        logger.warning("TMDB enhance failed: %s", e)
    return info
