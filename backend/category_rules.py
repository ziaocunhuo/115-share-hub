"""六分类判定：电影 / 电视剧 / 综艺 / 动漫 / 动画片（儿童）/ 纪录片。

分类键（存 media_items.category 与识别结果 category 字段）：
    movie    电影
    tv       电视剧
    variety  综艺
    anime    动漫
    cartoon  动画片（小孩年龄段的内容）
    doc      纪录片

判定优先级（从高到低）：
    1. 综艺：TMDB genre 含「Reality」/「真人秀」/「综艺」。
    2. 纪录片：genre 含「Documentary」/「纪录」。
    3. 动画片（儿童）：genre 含「Animation」/「动画」，且同时含
       「Kids」/「儿童」genre，或 keywords 命中「儿童向」（kids/children/少儿…）。
    4. 动漫：genre 含「Animation」/「动画」（无儿童信号）。
    5. 电视剧 / 电影：按 media_type 兜底（tv → tv，其余 → movie）。

⚠️ 不能用 Family/家庭 genre 判「儿童动画」——《千与千寻》也是 Family+Animation，
   但它是成人向动画。TMDB 可靠的儿童信号是 Kids（儿童）genre。

⚠️ 兼容性：老数据 category 只有 'movie'/'tv'，新逻辑都认。
    'tv' 语义（分集、聚合）在 anime/variety/cartoon/doc 上同样成立——
    所以这些分类也按「有集号 → 按集聚合」处理。
"""
from typing import Any, Dict, List, Optional

# ---- 分类键 → 中文名 ----
# tv 用「剧集」（与 tgto123/外部媒体库目录名一致）；「电视剧」作为反向 alias 仍可归一化。
CATEGORY_LABELS = {
    "movie": "电影",
    "tv": "剧集",
    "variety": "综艺",
    "anime": "动漫",
    "cartoon": "动画片",
    "doc": "纪录片",
}

# 全部分类（前端筛选顺序）
ALL_CATEGORIES = ["movie", "tv", "variety", "anime", "cartoon", "doc"]

# 这些分类是「分集型」：有集号时按集处理（去重版本、S01E 命名、聚合展示）
EPISODE_CATEGORIES = {"tv", "anime", "variety", "cartoon", "doc"}

# TMDB genre → 分类的关键词映射（中英文都列，因为 TMDB 返回的 genre 名随语言变）
_GENRE_RULES = [
    # (关键词列表, 命中后的分类)
    (["reality", "综艺", "真人秀", "reality tv"], "variety"),
    (["documentary", "纪录"], "doc"),
    (["animation", "动画", "anime", "anima"], "anime"),
    (["kids", "儿童", "儿童向"], "kids"),     # TMDB 的 Kids genre = 明确的儿童向作品
    (["family", "家庭"], "family"),           # Family genre 太宽（千与千寻也是 Family），只作辅助
]

# 分类别名 → 分类键（normalize_category 用）
_CATEGORY_ALIASES = {
    "电影": "movie", "电视剧": "tv", "剧集": "tv", "综艺": "variety",
    "动漫": "anime", "动画": "anime", "动画片": "cartoon", "儿童动画": "cartoon",
    "纪录片": "doc", "记录片": "doc", "tv_show": "tv", "show": "tv",
    "series": "tv", "variety_show": "variety", "kids": "cartoon",
}

# keywords 里命中这些词 → 儿童向内容（动画片）
# 注意：不要放「动画/animation」——成人番剧也带这个 keyword，放了会把番剧判成儿童片
_KIDS_KEYWORDS = [
    "kids", "children", "child", "toddler", "preschool", "juvenile", "pupil",
    "儿童", "小孩", "幼儿", "亲子", "童真", "宝宝", "学龄", "少儿", "启蒙",
]


def _has_kids_keyword(kblob: str) -> bool:
    """keywords 文本里是否命中「儿童向」标记。"""
    if not kblob:
        return False
    return any(kw in kblob for kw in _KIDS_KEYWORDS)


def category_label(key: Optional[str]) -> str:
    """分类键 → 中文名；未知键回退到「电影」。"""
    return CATEGORY_LABELS.get((key or "").strip().lower(), CATEGORY_LABELS["movie"])


def is_episode_category(key: Optional[str]) -> bool:
    """该分类是否按「分集」处理（有集号 → 分集命名/去重/聚合）。"""
    return (key or "").strip().lower() in EPISODE_CATEGORIES


def is_valid_category(value: Any) -> bool:
    """是否是已知分类键或已知别名。"""
    v = str(value or "").strip().lower()
    if v in CATEGORY_LABELS:
        return True
    return v in _CATEGORY_ALIASES


def use_episode_naming(category: Optional[str], season: Any = None, episode: Any = None) -> bool:
    """该条目是否用「SxxExx」命名（并建 Season 目录）。

    - 电影：永远否
    - 电视剧：是（即使没解析出集号，命名里给 S01E01）
    - 动漫/综艺/动画片/纪录片：只有解析出季/集号才用（剧场版/单片按电影命名）
    """
    cat = (category or "").strip().lower()
    if not is_episode_category(cat):
        return False
    if cat == "tv":
        return True
    return season is not None or episode is not None


def has_episode_info(info: Any) -> bool:
    """识别结果里是否带季/集号。"""
    if not isinstance(info, dict):
        return False
    return info.get("season") is not None or info.get("episode") is not None


def is_episode_entry(category: Optional[str], info: Any = None) -> bool:
    """该条目是否按「一集」处理（分集命名 + 同集多版本去重）。

    电视剧恒成立；其它分集型分类需要识别出集号才算（否则剧场版会被误当成「第 1 集」）。
    """
    cat = (category or "").strip().lower()
    if not is_episode_category(cat):
        return False
    if cat == "tv":
        return True
    if isinstance(info, dict):
        return has_episode_info(info)
    return False


def classify_by_genres(genres: List[str], media_type: str = "movie",
                        title: str = "", keywords: Optional[List[str]] = None) -> str:
    """按 TMDB genre（+keywords）判定分类。

    :param genres: TMDB genre 名列表（中文或英文都认）
    :param media_type: TMDB media_type（movie / tv）
    :param title: 标题，保留给未来的启发式
    :param keywords: TMDB keywords 名列表，用于「儿童向」辅助判定

    ⚠️ Family（家庭）genre 不能用来判「儿童动画」——《千与千寻》也是 Family+Animation，
       但它是成人向。TMDB 真正的儿童向信号是 Kids（儿童）genre。
    """
    gl = [str(g or "").strip().lower() for g in (genres or []) if g]
    blob = " ".join(gl)
    kblob = " ".join(str(k or "").strip().lower() for k in (keywords or []) if k)

    # 1. 综艺
    if any(kw in blob for kw in _GENRE_RULES[0][0]):
        return "variety"
    # 2. 纪录片
    if any(kw in blob for kw in _GENRE_RULES[1][0]):
        return "doc"
    # 3/4. 动画系
    has_anim = any(kw in blob for kw in _GENRE_RULES[2][0])
    has_kids_genre = any(kw in blob for kw in _GENRE_RULES[3][0])
    if has_anim:
        if has_kids_genre or _has_kids_keyword(kblob):
            return "cartoon"
        return "anime"
    # 无 Animation genre，但 Kids genre / 儿童向 keywords 明确 → 儿童节目
    if has_kids_genre or _has_kids_keyword(kblob):
        return "cartoon"
    # 5. 兜底
    return "tv" if (media_type or "movie") == "tv" else "movie"


def normalize_category(value: Any, media_type: str = "movie") -> str:
    """把任意来源的 category 归一化成六分类键之一。

    'movie'/'tv' 直接过；'tv_show'/'电视剧' 等中文与别名映射；未知回退。
    """
    v = str(value or "").strip().lower()
    if v in CATEGORY_LABELS:
        return v
    if v in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[v]
    return "tv" if (media_type or "movie") == "tv" else "movie"
