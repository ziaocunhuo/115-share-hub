"""模块 B：媒体库整理分享。

流程：指定多个 115 源目录 → 递归扫描视频文件 → regex+TMDB 识别 →
按作品分组 → 在视频根目录建作品文件夹并整理(重命名+移动) →
对作品根文件夹生成永久分享 → 分享成功后删除作品文件夹。

识别失败的文件：跳过不动（不分享不删）。
画质标签(4K/DV/HDR 等)：从原文件名提取并保留到标准名末尾。
"""
import asyncio
import json
import logging
import os
import re
from pathlib import Path
import time
from collections import defaultdict
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple

from p115_client import P115Client
from database import TaskModel, SettingsModel, ShareLinkModel, MediaModel, file_fingerprint
from config import STRM_DIR
from ai_service import regex_parse, VIDEO_EXT
import tmdb_service
import category_rules

logger = logging.getLogger(__name__)

SHARE_INTERVAL = float(os.getenv("LIBRARY_SHARE_INTERVAL", "3"))  # 防风控：分享间隔秒
MOVE_INTERVAL = float(os.getenv("LIBRARY_MOVE_INTERVAL", "0.5"))

# 画质标签提取（保留到标准名）
_QUALITY_TAGS = [
    ("4K", re.compile(r"(?:2160p|4K|UHD)", re.I)),
    ("DV", re.compile(r"\bDV\b|DoVi|Dolby ?Vision", re.I)),
    ("HDR", re.compile(r"HDR(?:10\+?)?", re.I)),
    ("1080p", re.compile(r"1080p", re.I)),
    ("720p", re.compile(r"720p", re.I)),
    ("BluRay", re.compile(r"BluRay|BDRip|REMUX", re.I)),
    ("WEB-DL", re.compile(r"WEB-?DL|WEBRip", re.I)),
]


# 编码 / 音轨标签提取（与画质一样从源文件名里捞，缺就省略）
# 音轨返回「命中原词的大写」（DDP5.1 / DTS-HD / ATMOS …），与云端既有命名一致，
# 保证「现名 → 再提取 → 重渲染」幂等，巡检不会因标签大小写/取舍差异反复改名重传。
_AUDIO_RE = re.compile(
    r"\b(AAC|EAC3|AC3|DTS(?:-HD)?(?:\.?MA)?|TrueHD|Atmos|FLAC"
    r"|DDP\d?(?:\.\d)?|Dolby\s?Digital)\b", re.I)


def extract_codec_audio(*names: str) -> Tuple[str, str]:
    """从文件名（和父目录名）提取编码与音轨，归一化为短标签。"""
    joined = " ".join(n for n in names if n)
    codec = ""
    if re.search(r"\b(?:HEVC|H\.?265|x265)\b", joined, re.I):
        codec = "HEVC"
    elif re.search(r"\b(?:AVC|H\.?264|x264)\b", joined, re.I):
        codec = "H.264"
    m = _AUDIO_RE.search(joined)
    audio = m.group(1).upper() if m else ""
    return codec, audio


def _extract_quality(*names: str) -> str:
    """从文件名（和父目录名）提取画质标签。

    源目录常见「剧名 (年份)【4K DV】/S01E01.mkv」——画质只写在父目录里，
    文件名本身没有。只看文件名会丢标签，导致作品目录里全是无画质的裸集名。
    """
    joined = " ".join(n for n in names if n)
    return " ".join(label for label, pat in _QUALITY_TAGS if pat.search(joined))


# 同集多版本时的画质优先级（分数高者胜）
_QUALITY_RANK = {"DV": 6, "HDR": 5, "4K": 4, "BluRay": 3, "WEB-DL": 2, "1080p": 1, "720p": 0}


def _quality_rank(info: Dict[str, Any]) -> int:
    """画质评分：标签集合加权求和，用于同集多版本择优。"""
    tags = set((info.get("quality") or "").split())
    return sum(_QUALITY_RANK.get(t, 1) for t in tags)


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', " ", s).strip(" .")


# ---------- 命名模板（魔法变量） ----------
# 作品目录/文件名按模板渲染，支持的变量见 _TEMPLATE_VARS。
# 默认目录模板产出 `美人图 (2008) {tmdb-60192}` 这种带 TMDB 标记的名字：
# 标记留在文件名里，刮削工具（Emby/媒体库）可据此精准匹配，且同名作品不会混淆。
DEFAULT_DIR_TEMPLATE = "{title} ({year}) {tmdb-id}"
# 媒体库标准（用户指定，照 115 云盘译文规范）：
#   剧集 `凡人修仙传 第198集 1080p HEVC AAC`
#   电影 `奥本海默 (2023) 4K HDR BluRay HEVC AAC`
# 缺项自动省略，不写 Unknown；多季作品季号在前（第2季 第3集）。
DEFAULT_EPISODE_TEMPLATE = "{title} {season_label}第{episode}集 {quality} {codec} {audio}"
DEFAULT_MOVIE_TEMPLATE = "{title} ({year}) {quality} {codec} {audio}"

# 模板里可用的魔法变量
_TEMPLATE_VARS = {
    "title": "作品标题",
    "year": "年份（无则 Unknown）",
    "tmdb-id": "TMDB ID，渲染成 {tmdb-60192}",
    "quality": "画质标签（4K/DV/HDR…）",
    "codec": "视频编码（HEVC/H.264）",
    "audio": "音轨（AAC/DDP5.1/DTS-HDMA…）",
    "season": "季号（数字）",
    "season_label": "多季作品渲染成「第2季 」，单季为空",
    "episode": "集号（数字）",
    "sxx": "季号 2 位（01）",
    "exx": "集号 2 位（01）",
    "ext": "扩展名（不含点）",
    "category": "类型（movie/tv/variety/anime/cartoon/doc）",
}


def _tmdb_marker(info: Dict[str, Any]) -> str:
    """渲染 TMDB 标记：{tmdb-60192}。没有 tmdb_id 时返回空串。"""
    tid = info.get("tmdb_id")
    if not tid:
        return ""
    return f"{{tmdb-{tid}}}"


def render_template(template: str, info: Dict[str, Any], ext: str = "") -> str:
    """按模板渲染作品目录名/文件名。

    未知变量原样保留（便于用户自定义标记），空值退化为 Unknown / 留空。
    """
    year = info.get("year") or "Unknown"
    season = int(info.get("season") or 1)
    episode = int(info.get("episode") or 1)
    values = {
        "title": info.get("title") or "",
        "year": str(year),
        "tmdb-id": _tmdb_marker(info),
        "quality": info.get("quality") or "",
        "codec": info.get("codec") or "",
        "audio": info.get("audio") or "",
        "season_label": info.get("season_label") or "",
        "season": str(season),
        "episode": str(episode),
        "sxx": f"{season:02d}",
        "exx": f"{episode:02d}",
        "ext": (ext or "").lower(),
        "category": info.get("category") or "",
    }
    out = template or ""
    for k, v in values.items():
        out = out.replace("{" + k + "}", v)
    # 折叠多余空白 + 收拾空标记留下的多余空格（"标题 () {tmdb-}" 之类）
    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    out = re.sub(r"\(\s*\)", "()", out)
    # 画质为空时去掉空标签 【】
    out = re.sub(r"【\s*】", "", out)
    # 新模板缺项省略：折叠空括号与重复空格（"标题 (2023)  " → "标题 (2023)"）
    out = re.sub(r"[ 	]{2,}", " ", out).strip()
    out = out.replace(" (Unknown)", "").replace("(Unknown)", "")
    return _safe_name(out)


def _dir_template() -> str:
    t = (SettingsModel.get("lib_dir_template") or "").strip()
    return t or DEFAULT_DIR_TEMPLATE


def _episode_template() -> str:
    t = (SettingsModel.get("lib_episode_template") or "").strip()
    return t or DEFAULT_EPISODE_TEMPLATE


def _movie_template() -> str:
    t = (SettingsModel.get("lib_movie_template") or "").strip()
    return t or DEFAULT_MOVIE_TEMPLATE


def _is_video(name: str) -> bool:
    return ("." + name.rsplit(".", 1)[-1].lower() if "." in name else "") in VIDEO_EXT


def _is_dir(item: Dict[str, Any]) -> bool:
    # 目录条目有 cid 且无 fid/s；文件条目有 fid
    return "cid" in item and "fid" not in item


def _item_id(item: Dict[str, Any]) -> str:
    return str(item.get("cid") or item.get("fid") or item.get("id"))


def scan_videos(client: P115Client, root_cid: str, root_path: str = "",
                errors: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """递归扫描某目录下所有视频文件，返回 [{name, fid, size, path, sha, parent_name}]。

    :param errors: 可选收集器，扫描失败的目录路径会追加进来（用于区分「空目录」与「API 异常」）。
    """
    found: List[Dict[str, Any]] = []
    # (cid, 路径, 父目录名)
    stack = [(root_cid, root_path or root_cid, "")]
    visited = set()
    while stack:
        cid, path, parent_name = stack.pop()
        if cid in visited:
            continue
        visited.add(cid)
        try:
            items = client.list_all_files(cid=cid)
        except Exception as e:
            logger.warning(f"扫描目录 {path} 失败: {e}")
            if errors is not None:
                errors.append(f"{path}: {e}")
            continue
        for it in items:
            name = it.get("n") or it.get("name") or ""
            if not name:
                continue
            cur_path = f"{path}/{name}" if path else name
            if _is_dir(it):
                stack.append((_item_id(it), cur_path, name))
            elif _is_video(name):
                found.append({
                    "name": name,
                    "fid": str(it.get("fid")),
                    "size": it.get("s", 0),
                    "path": cur_path,
                    "parent_name": parent_name,
                    "sha": (it.get("sha") or "").upper(),
                })
    return found


async def identify_file(client: P115Client, name: str,
                        parent_name: Optional[str] = None,
                        tmdb_cache: Optional[Dict[str, Optional[Dict[str, Any]]]] = None
                        ) -> Optional[Dict[str, Any]]:
    """识别单个视频：regex 解析标题/季集/年份 + TMDB 中文刮削。

    :param parent_name: 父目录名。源目录常见「父目录=剧名(年份)，文件=裸集号」，
        文件名本身没剧名时用它兜底（否则每集被当成独立作品）。
    :param tmdb_cache: 可选的跨文件缓存 dict，键为「标题|年份|分类」。
        传入后同一作品的多集只刮削一次 TMDB（tmdb_service 本身也有缓存，
        这里再加一层可避免连缓存键构造和重复查表）。
    :return: 识别结果；标题为空（只有集号/纯年份，猜不出作品）时返回 None，由调用方跳过。
    """
    base = regex_parse(name, fallback_title=parent_name)
    quality = _extract_quality(name, parent_name or "")
    # 猜不出真实标题 → 不硬凑作品名（否则生成 "S01E01 (Unknown)" 这种空壳作品文件夹）。
    # 例外：文件名自带 TMDB 标注（`(tmdbid=106449)`）时身份已确定，不靠标题也能入库。
    hinted_id = str(base.get("tmdb_id") or "").strip()
    if not base.get("title") and not hinted_id:
        return None
    # TMDB 取中文名/年份：有 id 标注就直接按 id 取详情（标题匹配对中文短名极不可靠，
    # 实测「凡人修仙传(2020)(tmdbid=106449).S01E201…」按标题搜不到 → 整组被丢弃）
    tmdb = None
    if tmdb_service.tmdb_enabled():
        ckey = f"{base['title']}|{base.get('year') or ''}|{base.get('category') or ''}"
        if hinted_id:
            ckey = f"id:{hinted_id}"
        if tmdb_cache is not None and ckey in tmdb_cache:
            tmdb = tmdb_cache[ckey]
        elif hinted_id:
            tmdb = await tmdb_service.detail_by_id(hinted_id, base.get("category") or "")
            if tmdb_cache is not None:
                tmdb_cache[ckey] = tmdb
        else:
            tmdb = await tmdb_service.scrape(base["title"], base.get("year"), base.get("category"))
            if tmdb_cache is not None:
                tmdb_cache[ckey] = tmdb
    if tmdb:
        title = tmdb.get("name") or base["title"]
        # 年份：原文件/父目录的年份优先，TMDB 年份只在原文件没年份时用，
        # 且未来年份（> 当前年+1）不可信，不采纳。
        year = base.get("year") or _plausible_year(tmdb.get("year"))
        season = base.get("season")
        episode = base.get("episode")
        # 六分类（电影/电视剧/综艺/动漫/动画片/纪录片）——靠 TMDB genre 判定。
        # 刮削失败（无 genres）时退回原规则判定（movie/tv）。
        category = category_rules.classify_by_genres(
            tmdb.get("genres") or [], tmdb.get("media_type") or "movie", title,
            tmdb.get("keywords") or [])
        if not (tmdb.get("genres") or []):
            category = "tv" if tmdb.get("media_type") == "tv" else base["category"]
    else:
        title = base["title"]
        year = base.get("year")
        category = base["category"]
        season = base.get("season")
        episode = base.get("episode")
    if not title and hinted_id:
        # 有 id 标注但 TMDB 查详情失败：标题退回父目录名/原解析，身份仍用标注 id，
        # 不因为一次刮削失败把整部作品丢掉。
        title = base.get("title") or (parent_name or "").strip()
    if not title:
        return None
    return {
        "title": _safe_name(title),
        "year": year,
        "category": category_rules.normalize_category(category),
        "season": season,
        "episode": episode,
        "quality": quality,
        "tmdb_id": (tmdb or {}).get("tmdb_id") or hinted_id or None,
        "poster_url": (tmdb or {}).get("poster_url") or "",
        "overview": (tmdb or {}).get("overview") or "",
        "rating": (tmdb or {}).get("rating") or 0,
    }


def _plausible_year(year: Any) -> Optional[int]:
    """过滤不可信年份：非数字、非 1900-2100、未来年份都丢。"""
    try:
        y = int(year)
    except (TypeError, ValueError):
        return None
    if y < 1900 or y > datetime.now().year + 1:
        return None
    return y


def _group_key(info: Dict[str, Any]) -> str:
    """作品分组键：有 tmdb_id 用它（同一作品不同集/不同源必然一致）；
    否则按 category+title+year（剧集同剧多季也合并）。"""
    tmdb_id = info.get("tmdb_id")
    if tmdb_id:
        return f"tmdb:{tmdb_id}"
    return f"{info['category']}|{info['title']}|{info.get('year') or ''}"

def _work_folder_name(info: Dict[str, Any]) -> str:
    """作品目录名：默认 `标题 (年份) {tmdb-60192}`，模板可在设置里改。"""
    return render_template(_dir_template(), info)


# Windows 文件名禁用字符（含全角变体），建目录/文件前统一清洗
_WIN_INVALID_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_win_segment(s: str) -> str:
    """清洗单个路径段：去非法字符、去首尾点空格、Windows 保留名兜底。"""
    s = _WIN_INVALID_RE.sub(" ", s or "").strip(" .")
    # Windows 保留设备名（CON/PRN/AUX/NUL/COM1…）会让 mkdir 失败
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?", s):
        s = "_" + s
    return s or "_"


def _shorten_segment(seg: str, max_chars: int = 120) -> str:
    """单段过长会让整路径超 260（或 strm 名本身过长）→ 截到 max_chars。"""
    seg = (seg or "").strip()
    if len(seg) <= max_chars:
        return seg
    return seg[: max_chars - 1].rstrip(" .") + "…"


def strm_relative_dirs(media_info: Dict[str, Any]) -> List[str]:
    """算 strm 所在的相对目录段（不含根、不含文件名），顺序即层级。

    树结构对齐 tgto123：
        <分类中文名>/<作品目录名>[/Season N]
    - 分类中文名走 category_rules.category_label（tv → 剧集）
    - 作品目录名走 _work_folder_name（`{title} ({year}) {tmdb-id}`）
    - 仅 use_episode_naming 为真时加 Season 层，季号不补零（对齐 tgto123: Season 1）
    - 无刮削信息 → 返回 []，落到「未分类」由调用方兜底
    """
    if not media_info or not media_info.get("title"):
        return []
    cat = category_rules.normalize_category(media_info.get("category") or "movie")
    segs = [_safe_win_segment(category_rules.category_label(cat))]
    work = _shorten_segment(_work_folder_name(media_info))
    segs.append(_safe_win_segment(work))
    if category_rules.use_episode_naming(cat, media_info.get("season"),
                                         media_info.get("episode")):
        season = int(media_info.get("season") or 1)
        segs.append(f"Season {season}")
    return [s for s in segs if s]


def build_strm_path(media_info: Dict[str, Any], strm_file_name: str,
                    root_dir: Path = None) -> Path:
    """构建完整 strm 路径：STRM_DIR / 分类 / 作品 / [Season N] / 文件名。

    - 文件名 stem 由调用方决定（整理场景传原始 file_name 的 stem），
      这里只负责套目录层级 + 单段清洗 + 长路径防护。
    - Windows 长路径 >255 会失败：逐层压缩（作品名 → 分类）兜底，仍超长则
      截断 stem。极端情况下文件名降到 8 字符仍超长（几乎不可能）→ 抛 ValueError，
      由调用方决定是否降级落到未分类。
    """
    root = root_dir or STRM_DIR
    base_segs = strm_relative_dirs(media_info)
    fname = _shorten_segment(_safe_win_segment(strm_file_name), 200)

    def _assemble(segs: List[str], name: str) -> Path:
        p = Path(root, *segs, name)
        return Path("\\\\?\\" + str(p.resolve())) if str(p).startswith("\\\\?\\") else p

    # 逐层尝试缩短作品目录名
    for cap in (120, 80, 50, 30, 20, 12):
        segs = list(base_segs)
        if len(segs) >= 2:
            segs[1] = _shorten_segment(segs[1], cap)
        cand = _assemble(segs, fname)
        if len(str(cand)) <= 250:
            return cand
    # 兜底：截 stem
    stem = Path(fname).stem
    ext = Path(fname).suffix
    for cap in (150, 100, 60, 30, 8):
        short = (_shorten_segment(stem, cap) or "x") + ext
        cand = _assemble(base_segs, short)
        if len(str(cand)) <= 250:
            return cand
    raise ValueError(f"strm 路径过长无法收敛: {base_segs} / {strm_file_name}")


def _episode_file_name(info: Dict[str, Any], ext: str) -> str:
    """剧集文件名：默认 `凡人修仙传 第198集 1080p HEVC AAC.mkv`。

    多季作品（媒库里同名作品出现不止一个季）加季号前缀 `第2季 第3集`，
    否则不同季的同集号会算出同名文件互相覆盖。
    """
    info2 = dict(info)
    if "season_label" not in info2:
        info2["season_label"] = _season_label(info2)
    return render_template(_episode_template(), info2, ext) + f".{ext}"


def _season_label(info: Dict[str, Any]) -> str:
    """多季作品返回 `第N季 `（带尾空格），单季/未知返回空串。"""
    season = info.get("season")
    if season is None:
        return ""
    try:
        rows = MediaModel.list_by_work(name=info.get("title"),
                                       tmdb_id=info.get("tmdb_id"))
        seasons = {int(r.get("season") or 1) for r in rows}
        if len(seasons) > 1:
            return f"第{int(season)}季 "
    except Exception:
        logger.warning("季号前缀判定失败: %s", info.get("title"), exc_info=True)
    return ""


def _movie_file_name(info: Dict[str, Any], ext: str) -> str:
    """电影文件名：默认 `奥本海默 (2023) 4K HDR BluRay HEVC AAC.mkv`。无年份时省略括号。"""
    name = render_template(_movie_template(), info, ext)
    name = name.replace(" (Unknown)", "").replace("(Unknown)", "")
    return name + f".{ext}"


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else "mp4"


def _fold_stem(name: str) -> str:
    """作品目录名去掉 TMDB 标记后的「标题 (年份)」部分，用于匹配旧目录。

    旧版整理产出的是 `美人图 (2008)`，新版模板产出 `美人图 (2008) {tmdb-60192}`。
    两者是同一个作品，匹配时要把 `{tmdb-...}` 标记剥掉再比。
    """
    return re.sub(r"\s*\{tmdb-[^}]*\}", "", name or "").strip()


def _match_existing_work_dir(client: P115Client, library_cid: str,
                             wanted: str) -> Optional[str]:
    """在视频根目录里找同名作品目录（忽略 TMDB 标记差异），返回其 cid。

    重跑整理时源目录里往往还是同一批文件（复制品），目标作品目录已经存在。
    若不匹配就会新建出第二个 `无声的回响 (2026) {tmdb-xxx}` 目录，作品被拆散。
    """
    stem = _fold_stem(wanted)
    try:
        for it in client.list_all_files(library_cid):
            if not _is_dir(it):
                continue
            name = it.get("n") or it.get("name") or ""
            if name == wanted or _fold_stem(name) == stem:
                return _item_id(it)
    except Exception:
        logger.exception("查找已有作品目录失败: %s", wanted)
    return None


async def organize_and_share(
    task_id: int,
    client: Optional[P115Client],
    source_cids: List[str],
    library_cid: str,
    dry_run: bool = False,
    delete_after: bool = False,
):
    """模块 B 主流程。

    :param source_cids: 待扫描的源目录 cid 列表
    :param library_cid: 视频根目录 cid（整理后的作品文件夹放这里）
    :param dry_run: True=只扫描+识别+打印整理/分享清单，不实际执行
    :param delete_after: True=分享成功后删除作品文件夹（=删源）；默认保留
    """
    if not client:
        TaskModel.update(task_id, status="failed", message="未登录 115 账号")
        return

    TaskModel.update(task_id, status="running", progress=0, message="扫描源目录视频文件...")
    all_videos: List[Dict[str, Any]] = []
    scan_errors: List[str] = []
    for cid in source_cids:
        all_videos.extend(scan_videos(client, cid, errors=scan_errors))
    if not all_videos and scan_errors:
        TaskModel.update(task_id, status="failed",
                         message=f"扫描失败：源目录全部读取异常（可能 115 接口临时受限，稍后重试）。错误: {scan_errors[:3]}")
        return
    TaskModel.update(task_id, total=len(all_videos), progress=0,
                     message=f"扫描到 {len(all_videos)} 个视频文件，开始识别...")

    # 识别（串行调用 TMDB，避免突发请求）
    # 同作品只刮一次：一部剧 50 集共用一份 TMDB 结果，避免把接口打爆
    identified: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    tmdb_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    for idx, v in enumerate(all_videos):
        info = await identify_file(client, v["name"], parent_name=v.get("parent_name"),
                                   tmdb_cache=tmdb_cache)
        if not info or not info.get("title"):
            skipped.append(v)
        else:
            identified.append({**v, "info": info})
        TaskModel.update(task_id, progress=idx + 1,
                         message=f"识别中 {idx + 1}/{len(all_videos)}: {v['name'][:40]}")
        await asyncio.sleep(0.2)

    # 按作品分组
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in identified:
        groups[_group_key(item["info"])].append(item)

    # 同一作品内去重：sha 相同 = 同一份文件的多个副本（源目录常见「剧名(年份)」被复制成
    # 多个目录，每个目录再存一份全集）→ 只保留一个，其余跳过，避免作品目录里出现
    # "S01E01 (2).mkv" 这种重复集。
    dup_skipped: List[Dict[str, Any]] = []
    seen_sha: Dict[str, set] = defaultdict(set)
    for gkey, members in groups.items():
        kept: List[Dict[str, Any]] = []
        for m in members:
            sha = (m.get("sha") or "").upper()
            if sha and sha in seen_sha[gkey]:
                dup_skipped.append(m)
                continue
            if sha:
                seen_sha[gkey].add(sha)
            kept.append(m)
        groups[gkey] = kept
    groups = {k: v for k, v in groups.items() if v}

    # 同一集存在多个不同版本（如 WEB-DL 版 + DV 版）→ 只留画质最好的一个。
    # 否则整理后作品目录里会出现 "S01E11【4K WEB-DL】" 和 "S01E11【4K DV】" 两个同集文件。
    # 只对分集型作品生效：电影分组内多文件通常是不同版本，各留各的。
    ver_skipped: List[Dict[str, Any]] = []
    for gkey, members in groups.items():
        if not category_rules.is_episode_entry(members[0]["info"].get("category"),
                                              members[0]["info"]):
            continue
        by_ep: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
        for m in members:
            info = m["info"]
            by_ep[(info.get("season"), info.get("episode"))].append(m)
        kept: List[Dict[str, Any]] = []
        for key, lst in by_ep.items():
            if len(lst) == 1:
                kept.extend(lst)
                continue
            # 画质优先；画质相同则文件大的优先（通常是更完整版本）
            best = max(lst, key=lambda m: (_quality_rank(m["info"]), int(m.get("size") or 0)))
            kept.append(best)
            for m in lst:
                if m is not best:
                    ver_skipped.append(m)
        groups[gkey] = kept

    # 生成预演/执行计划
    plan = []
    used_folders: Dict[str, int] = {}
    for gkey, members in groups.items():
        info = members[0]["info"]
        folder = _work_folder_name(info)
        # 不同分组可能算出同一个作品目录名（如 TMDB 刮削偶发失败 → 同一剧被拆两组），
        # 加 " (2)" 后缀区分，避免执行时两个作品抢同一个 115 目录。
        if folder in used_folders:
            used_folders[folder] += 1
            folder = f"{folder} ({used_folders[folder]})"
        else:
            used_folders[folder] = 1
        files_plan = []
        used_names: Dict[str, int] = {}
        for m in members:
            m_info = m["info"]  # 集号/画质逐集不同，用各文件自己的 info
            ext = _ext(m["name"])
            new_name = (_episode_file_name(m_info, ext)
                        if category_rules.use_episode_naming(
                            m_info.get("category"), m_info.get("season"), m_info.get("episode"))
                        else _movie_file_name(m_info, ext))
            # 同组重名（不同压制版本的同一集）→ 加 " (2)" 后缀，避免 115 移入同目录冲突
            if new_name in used_names:
                used_names[new_name] += 1
                stem, e = os.path.splitext(new_name)
                new_name = f"{stem} ({used_names[new_name]}){e}"
            else:
                used_names[new_name] = 1
            files_plan.append({"from": m["path"], "fid": m["fid"], "to": new_name,
                               "size": m.get("size") or 0, "sha": m.get("sha") or "",
                               "info": m_info})
        plan.append({
            "work": folder,
            "category": info["category"],
            "year": info.get("year"),
            "tmdb_id": info.get("tmdb_id"),
            "quality": info.get("quality"),
            "files": files_plan,
        })

    summary_msg = (f"扫描 {len(all_videos)} 视频，识别成功 {len(identified)}，"
                   f"识别失败跳过 {len(skipped)}，重复副本跳过 {len(dup_skipped)}，"
                   f"同集多版本跳过 {len(ver_skipped)}，"
                   f"归并为 {len(plan)} 个作品")
    TaskModel.update(task_id, message=summary_msg + ("（预演，未执行）" if dry_run else ""))

    if dry_run:
        TaskModel.update(task_id, status="completed", progress=len(all_videos),
                         message=summary_msg + "；预演完成，未实际整理/分享/删除",
                         result=json.dumps({"dry_run": True, "plan": plan,
                                            "skipped": [s["path"] for s in skipped],
                                            "duplicates": [s["path"] for s in dup_skipped],
                                            "version_skipped": [s["path"] for s in ver_skipped]},
                                           ensure_ascii=False),
                        )
        return

    # 正式执行
    share_ok, share_fail = 0, 0
    dup_in_target = 0
    details = []
    for pi, p in enumerate(plan):
        work_folder = p["work"]
        TaskModel.update(task_id, message=f"整理作品 {pi+1}/{len(plan)}: {work_folder}")
        try:
            # 1. 作品文件夹：优先复用已存在的同名目录（忽略 TMDB 标记差异），
            #    否则新建。重跑整理时源目录里往往还是同一批文件，复用可避免作品被拆成两个目录。
            existing_cid = _match_existing_work_dir(client, library_cid, work_folder)
            existing_name = ""
            if existing_cid:
                for it in client.list_all_files(library_cid):
                    if _is_dir(it) and _item_id(it) == existing_cid:
                        existing_name = it.get("n") or it.get("name") or ""
                        break
            work_cid = existing_cid
            reused = bool(work_cid)
            if not work_cid:
                mkdir_r = client.create_directory(work_folder, parent_cid=library_cid)
                work_cid = (mkdir_r or {}).get("cid") or (mkdir_r or {}).get("file_id")
                if not work_cid and isinstance((mkdir_r or {}).get("data"), dict):
                    work_cid = mkdir_r["data"].get("cid")
            if not work_cid:
                share_fail += 1
                details.append({"work": work_folder, "error": "建目录失败"})
                continue
            await asyncio.sleep(MOVE_INTERVAL)

            # 2. 目录名升级到新模板（旧的 `标题 (年份)` → `标题 (年份) {tmdb-xxx}`）
            if existing_name != work_folder:
                client.rename_file(work_cid, work_folder)
                await asyncio.sleep(MOVE_INTERVAL)

            # 3. 逐个 move + rename 到作品文件夹
            #    先取目标目录已有文件的 sha：源目录里常残留同内容的「复制品」，
            #    直接 move 进去会撞名，115 自动加 " (1)" 后缀 → 作品目录出现重复文件、
            #    STRM 也跟着翻倍。sha 已在目标目录里的直接跳过，不再 move。
            existing_shas = set()
            for it in client.list_all_files(work_cid):
                if _is_dir(it):
                    continue
                sha = (it.get("sha") or it.get("sha1") or "").upper()
                if sha:
                    existing_shas.add(sha)
            for fp in p["files"]:
                sha = (fp.get("sha") or "").upper()
                if sha and sha in existing_shas:
                    dup_in_target += 1
                    continue
                client.move_file(work_cid, [fp["fid"]])
                await asyncio.sleep(MOVE_INTERVAL)
                client.rename_file(fp["fid"], fp["to"])
                await asyncio.sleep(MOVE_INTERVAL)
                if sha:
                    existing_shas.add(sha)

            # 4. 对作品文件夹生成永久分享
            TaskModel.update(task_id, message=f"生成分享: {work_folder}")
            sh = client.create_share([str(work_cid)], share_duration=-1)
            if not sh.get("state"):
                share_fail += 1
                details.append({"work": work_folder, "error": "创建分享失败", "resp": sh})
                continue
            sc = (sh.get("data") or {}).get("share_code")
            # 设长期 + 随机访问码 + 自动填充
            import random, string
            pwd = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
            client.update_share(sc, receive_code=pwd, share_duration=-1, auto_fill_recvcode=1)
            share_link = f"https://115.com/s/{sc}?password={pwd}"
            # 登记到 share_links 表：审核监控（monitor_audit_status）只认这张表，
            # 不登记的话这个分享永远不会被审核/违规自动取消。
            _register_share(sc, share_link, pwd, work_folder, len(p["files"]))
            share_ok += 1
            details.append({"work": work_folder, "share_link": share_link,
                            "share_code": sc, "files": len(p["files"]), "reused": reused,
                            "skipped_dup": dup_in_target})

            # 5. 为作品目录里的每个文件建记录 + 生成 STRM（上传到 115 媒体库目录）
            #    用作品目录的实际内容（而非计划），重跑整理时已存在的文件也能补上 STRM。
            final_files = _list_work_files(client, work_cid)
            strm_ok = _register_files_and_strm(sc, share_link, pwd, final_files, p["files"])
            details[-1]["strm"] = strm_ok

            # 6. 分享成功后按配置删除作品文件夹（delete_after=True 才会删源）
            if delete_after:
                client.delete_files([str(work_cid)])
                await asyncio.sleep(SHARE_INTERVAL)
        except Exception as e:
            logger.exception(f"整理作品失败 {work_folder}: {e}")
            share_fail += 1
            details.append({"work": work_folder, "error": str(e)})

    TaskModel.update(task_id, status="completed", progress=len(all_videos),
                     message=f"完成：分享成功 {share_ok}，失败 {share_fail}，"
                             f"识别失败跳过 {len(skipped)}，重复副本跳过 {len(dup_skipped)}，"
                             f"同集多版本跳过 {len(ver_skipped)}，"
                             f"目标已存在同名内容跳过 {dup_in_target}",
                     result=json.dumps({"share_ok": share_ok, "share_fail": share_fail,
                                        "deleted_source": bool(delete_after),
                                        "skipped": [s["path"] for s in skipped],
                                        "duplicates": [s["path"] for s in dup_skipped],
                                        "version_skipped": [s["path"] for s in ver_skipped],
                                        "details": details}, ensure_ascii=False))


def _register_share(share_code: str, share_link: str, receive_code: str,
                    work_folder: str, file_count: int):
    """把整理分享登记进 share_links 表。

    不登记的话 monitor_audit_status（审核监控）看不见这个分享码，
    分享被判定违规时不会自动取消。
    """
    try:
        from database import ShareLinkModel
        # 幂等：同名作品目录重跑整理时复用已有记录，不插重复行
        existing = ShareLinkModel.find_by_file(
            work_folder, None, notes_prefix="整理分享自动生成")
        if existing:
            lid = int(existing["id"])
        else:
            lid = ShareLinkModel.create(
                original_link=share_link,
                share_code=share_code,
                file_name=work_folder,
                file_size=0,
                file_type="folder",
                notes=f"整理分享自动生成，{file_count} 个文件",
            )
        ShareLinkModel.update(
            lid,
            status="shared",
            my_share_code=share_code,
            my_share_link=share_link,
            my_receive_code=receive_code,
            audit_status="unknown",
        )
        return lid
    except Exception:
        logger.exception(f"登记分享失败 {share_code}")
        return None


def _list_work_files(client: P115Client, work_cid: str) -> List[Dict[str, Any]]:
    """列出作品目录里的文件（整理后的最终状态）。"""
    out: List[Dict[str, Any]] = []
    for it in client.list_all_files(work_cid):
        if _is_dir(it):
            continue
        out.append({
            "name": it.get("n") or it.get("name") or "",
            "fid": str(it.get("fid") or ""),
            "size": it.get("s") or 0,
            "sha": (it.get("sha") or "").upper(),
        })
    return out


def _register_files_and_strm(share_code: str, share_link: str, receive_code: str,
                             final_files: List[Dict[str, Any]],
                             plan_files: Optional[List[Dict[str, Any]]] = None
                             ) -> Dict[str, Any]:
    """整理出的每个文件：建库记录 + 生成 STRM（并上传到 115 媒体库目录）。

    :param final_files: 作品目录里的实际文件（整理后的最终名字/fid/sha）。
    :param plan_files: 本次整理计划里的文件（带刮削信息 info）。
        按文件名把 info 匹配到 final_files，匹配不上的（重跑整理时目录里已有
        的老文件）退化为「按文件名解析」，保证也能生成 STRM、入媒体库。

    记录里填 my_share_code（不填 saved_pickcode）：播放走 play_service 的
    ②「分享直取」分支，源文件被删也能播，不撞 4200045。
    STRM 生成复用 task_service._generate_strm（redirect 模式 + 入媒体库 + 上传 115）。
    """
    from task_service import task_service  # 延迟导入：task_service 顶层 import 了本模块
    info_by_name: Dict[str, Dict[str, Any]] = {}
    for fp in (plan_files or []):
        info = fp.get("info") or {}
        if info:
            info_by_name[fp.get("to") or ""] = info
    # 作品级信息（标题/年份/TMDB id 同一作品内一致）：给计划外的文件兜底，
    # 否则 STRM 目录树里会出现「有无 tmdb 标记」两个作品目录。
    group_info: Dict[str, Any] = {}
    for fp in (plan_files or []):
        gi = fp.get("info") or {}
        if gi.get("title"):
            group_info = gi
            break
    ok, fail, no_info, reused_rec = 0, 0, 0, 0
    for ff in final_files:
        name = ff.get("name") or ""
        info = info_by_name.get(name) or {}
        if not info:
            # 重跑整理时目录里已存在的文件：按文件名解析出基础信息
            base = regex_parse(name)
            if base.get("title"):
                info = {
                    "title": group_info.get("title") or base.get("title"),
                    "year": group_info.get("year") or base.get("year"),
                    "category": group_info.get("category") or base.get("category") or "movie",
                    "season": base.get("season"),
                    "episode": base.get("episode"),
                    "quality": _extract_quality(name),
                    "tmdb_id": group_info.get("tmdb_id") or base.get("tmdb_id"),
                }
                no_info += 1
        if not info:
            fail += 1
            continue
        try:
            # 幂等：重跑整理时同名同 sha 的记录已存在 → 复用其 link_id
            # （STRM 里的 /play/{link_id}/ 必须对应最新分享，否则播放指向旧分享）
            existing = ShareLinkModel.find_by_file(name, ff.get("sha") or None,
                                                   notes_prefix="整理分享自动生成")
            if existing:
                lid = int(existing["id"])
                ShareLinkModel.update(
                    lid,
                    status="shared",
                    saved_file_id=ff.get("fid"),
                    my_share_code=share_code,
                    my_share_link=share_link,
                    my_receive_code=receive_code,
                    audit_status="unknown",
                )
                reused_rec += 1
            else:
                lid = ShareLinkModel.create(
                    original_link=share_link,
                    share_code=share_code,
                    receive_code=receive_code,
                    file_name=name,
                    file_size=ff.get("size") or 0,
                    file_type="file",
                    file_fp=file_fingerprint(name, ff.get("size") or 0),
                    file_sha=ff.get("sha") or None,
                    notes="整理分享自动生成",
                )
                ShareLinkModel.update(
                    lid,
                    status="shared",
                    saved_file_id=ff.get("fid"),
                    my_share_code=share_code,
                    my_share_link=share_link,
                    my_receive_code=receive_code,
                    audit_status="unknown",
                )
            # redirect 模式只需 link_id + 文件名，pickcode 可空
            task_service._generate_strm(lid, "", name, info)
            ok += 1
        except Exception as e:
            logger.exception(f"生成 STRM 失败 {name}: {e}")
            fail += 1
    return {"ok": ok, "fail": fail, "no_info": no_info, "reused": reused_rec}


def resolve_cid(client: P115Client, cid_or_path: str) -> str:
    """把用户输入的目录（cid 或绝对路径）解析成 cid。纯数字视为 cid，否则走 getid。"""
    if cid_or_path.isdigit():
        return cid_or_path
    r = client.get_cid_by_path(cid_or_path)
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    cid = data.get("cid") or (r.get("data") if isinstance(r.get("data"), str) else None)
    if not cid:
        raise ValueError(f"无法解析目录: {cid_or_path}（{r.get('error') or r}）")
    return str(cid)
