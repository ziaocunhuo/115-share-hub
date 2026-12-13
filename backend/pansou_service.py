"""盘搜（Pansou）监控服务：抓取 115 分享链接 + 过滤 + 版本择优 + 配置持久化。

盘搜项目：https://github.com/fish2018/pansou （官方文档见其 README）
默认接口地址（可在设置里改成自建实例）：
    http://localhost:8888

搜索接口：GET {api_base}/api/search?kw=<关键词>&cloud_types=115
返回结构：
    {"code":0, "message":"success",
     "data": {"total": N, "merged_by_type": {"115": [ {...}, ... ]}}}

单条结果字段：
    {"url": "https://115.com/s/xxx" | "https://115cdn.com/s/xxx?password=yyy",
     "password": "1111", "note": "标题描述", "datetime": "2025-09-05T02:00:46Z",
     "source": "tg:Lsp115", "images": [...]}

⚠️ 实测结论（务必遵守，2026-12 于自建实例验证）：
- **必须用 GET**：POST 走的是插件源（src=plugin），实测 115 类型返回 0 条；
  GET（src=all）走 TG 频道源，115 资源全部来自频道（source=tg:Lsp115 / tg:vip115hot 等）。
- **服务端 filter 可用**：`{"include":[...],"exclude":[...]}` 按**标题文本**匹配
  （实测 include=合集 只剩 1 条、exclude=电影 从 18 条降到 14 条）→ 可用作粗筛，
  但作品年份过滤仍需自己做（filter 不理解语义）。
- **ext 参数无效**（ext=mkv 直接 400，ext 必须是 JSON map）；res=tv / res=mv / sort=time 不改结果。
- 作品年份从 note 里正则 `(20\\d{2})` 提取；filter 的 include/exclude 匹配的是收录时间/文本，
  不是作品年份。
- 结果里有**已失效的分享**（115 返回 state=False）→ 调用方必须容错跳过。
- url 有两种形态：115.com/s/xxx 与 115cdn.com/s/xxx?password=yyy，
  password 也单独放在 password 字段里，两处都要认。
- 自建实例若设了 AUTH_ENABLED=true，需要 Authorization: Bearer <token>，
  可在配置里填用户名密码，本模块自动登录换 token。
"""
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import httpx

from database import SettingsModel

logger = logging.getLogger(__name__)

# 盘搜接口地址（可在设置里改，方便换源 / 用自建实例）
DEFAULT_API_BASE = "http://localhost:8888"

# 连接超时（自建实例地址不通时快速失败）/ 读取超时（TG 频道搜索可能要十几秒）
CONNECT_TIMEOUT = 8.0
READ_TIMEOUT = 30.0

# settings key
_CONFIG_KEY = "pansou_config"
_STATE_KEY = "pansou_monitor_state"

# 监控间隔默认值 / 最小值（秒）
DEFAULT_INTERVAL = 600
MIN_INTERVAL = 60

# 每个关键词最多取多少条（按收录时间倒序）
DEFAULT_LIMIT = 10
# 单次搜索的硬上限。全量扫描（kw=""）实测 feed 有 80+ 条，50 会截掉尾巴，
# 导致老候选永远看不到；这里放宽到 200，仍然只是本模块自己的防御性上限。
MAX_LIMIT = 200

# 单次扫描最多处理多少个分享（防风控）
# 10 太低：实测全量 feed 常年有 80+ 条，积压 50+ 条时一轮只清 10 条，
# 新资源一涌入就永远追不上。不转存模式只生成 STRM 不打 receive 接口，
# 30 条的 115 请求量（每条约 2~3 个 snap/files 请求）仍在安全区间。
MAX_SHARES_PER_SCAN = 30

# 版本策略
STRATEGY_HIGHEST = "highest_quality"   # 画质最高（默认）
STRATEGY_LOWEST = "lowest_size"        # 体积最小
STRATEGY_KEEP_BOTH = "keep_both"       # 两版都保留（最多 2 版）
VERSION_STRATEGIES = (STRATEGY_HIGHEST, STRATEGY_LOWEST, STRATEGY_KEEP_BOTH)
STRATEGY_LABELS = {
    STRATEGY_HIGHEST: "画质最高",
    STRATEGY_LOWEST: "体积最小",
    STRATEGY_KEEP_BOTH: "两版都保留（最多2版）",
}

# 视频扩展名（与 ai_service.VIDEO_EXT 一致；这里独立一份避免循环 import）
VIDEO_EXT = ".mp4 .mkv .avi .ts .m2ts .mov .wmv .flv .iso .strm".split()

_YEAR_RE = re.compile(r"(19|20)\d{2}")
# 115 分享链接（含 115cdn 镜像）
_SHARE_URL_RE = re.compile(
    r"https?://(?:115\.com|115cdn\.com|anxia\.com)/s/([a-zA-Z0-9]+)(?:\?password=([a-zA-Z0-9]+))?")
_PWD_RE = re.compile(r"[?&]password=([a-zA-Z0-9]+)")
# 磁力 info_hash（btih 32 位 hex 或 40 位 base32/hex）
_BTIH_RE = re.compile(r"[?&]xt=urn:btih:([a-zA-Z0-9]{32,40})", re.I)

# 多网盘：盘搜 cloud_type → provider 名 + 该网盘的分享链接正则（提取分享码+口令）。
# 口令提取各网盘形态不一，正则抓不到时留空，由上层 provider.parse_share 再处理。
# 夸克：pan.quark.cn/s/{code}?pwd=xxx（?password 也可能有）
# 百度：pan.baidu.com/s/{code}?pwd=xxx；提取码 4 位
# 天翼：cloud.189.cn/t/{code} 或 web/v/{code}?code=xxx
# UC：drive.uc.cn/s/{code}（口令可能在 url 的 pwd/extractcode）
# 139：yun.139.com 分享（盘搜暂无 139 type，预留）
# 豆包：相关搜索里暂无独立 type，P6 再看
_CLOUD_PROVIDER_MAP: Dict[str, Dict[str, Any]] = {
    "115": {
        "provider": "115",
        "url_re": _SHARE_URL_RE,
        "pwd_re": _PWD_RE,
    },
    "quark": {
        "provider": "quark",
        "url_re": re.compile(r"https?://pan\.quark\.cn/s/([a-zA-Z0-9]+)", re.I),
        "pwd_re": re.compile(r"[?&](?:pwd|password|passcode)=([a-zA-Z0-9]+)", re.I),
    },
    "baidu": {
        "provider": "baidu",
        "url_re": re.compile(r"https?://pan\.baidu\.com/s/([a-zA-Z0-9_\-]+)", re.I),
        "pwd_re": re.compile(r"[?&](?:pwd|password)=([a-zA-Z0-9]+)", re.I),
    },
    "tianyi": {
        "provider": "tianyi",
        "url_re": re.compile(r"https?://cloud\.189\.cn/(?:t|web/v|webclient|share)/([a-zA-Z0-9]+)", re.I),
        "pwd_re": re.compile(r"[?&](?:code|pwd|password|accessCode)=([a-zA-Z0-9]+)", re.I),
    },
    "uc": {
        "provider": "uc",
        "url_re": re.compile(r"https?://drive\.uc\.cn/s/([a-zA-Z0-9]+)", re.I),
        "pwd_re": re.compile(r"[?&](?:pwd|password|passcode|extractcode)=([a-zA-Z0-9]+)", re.I),
    },
}
# 盘搜支持且 P1 起可搜索的 type（不含 mobile/magnet；magnet 走单独磁力通道）
SEARCHABLE_CLOUD_TYPES = ("115", "quark", "baidu", "tianyi", "uc")

# 运行状态（持久化到 settings）
_state: Dict[str, Any] = {
    "last_scan": None,        # 上次扫描时间
    "last_total": 0,          # 上次扫描到的候选数
    "last_added": 0,          # 上次实际入库数
    "last_results": [],       # 上次扫描结果明细（最近 50 条）
    "running": False,
    "error": "",
}


def _default_config() -> Dict[str, Any]:
    return {
        "enabled": False,
        "api_base": DEFAULT_API_BASE,       # 盘搜地址（可填自建实例，如 http://192.168.1.100:8888）
        "auth_user": "",                    # 自建实例开了 AUTH_ENABLED 时填用户名
        "auth_pass": "",                    # 自建实例开了 AUTH_ENABLED 时填密码
        "interval": DEFAULT_INTERVAL,
        "keywords": [],            # 关键词列表
        "limit": DEFAULT_LIMIT,    # 每关键词取多少条
        "min_year": 0,            # 作品年份下限（0=不限）
        "max_year": 0,            # 作品年份上限（0=不限）
        "name_blacklist": [],      # 名称黑名单（命中排除）
        "name_whitelist": [],      # 名称白名单（填了则必须命中其一）
        "formats": [],             # 文件格式限制（如 [".mkv", ".mp4"]）；空=所有视频格式
        "version_strategy": STRATEGY_HIGHEST,
    }


def load_config() -> Dict[str, Any]:
    """读配置（settings.pansou_config，JSON）。"""
    cfg = _default_config()
    try:
        raw = SettingsModel.get(_CONFIG_KEY, "") or ""
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in cfg})
    except Exception:
        logger.warning("读取盘搜配置失败，使用默认配置", exc_info=True)
    # 归一化
    cfg["keywords"] = [str(k).strip() for k in (cfg.get("keywords") or []) if str(k).strip()]
    cfg["name_blacklist"] = [str(k).strip() for k in (cfg.get("name_blacklist") or []) if str(k).strip()]
    cfg["name_whitelist"] = [str(k).strip() for k in (cfg.get("name_whitelist") or []) if str(k).strip()]
    cfg["formats"] = [str(k).strip().lower() for k in (cfg.get("formats") or []) if str(k).strip()]
    try:
        cfg["interval"] = max(MIN_INTERVAL, int(cfg.get("interval") or DEFAULT_INTERVAL))
    except (TypeError, ValueError):
        cfg["interval"] = DEFAULT_INTERVAL
    try:
        cfg["limit"] = max(1, min(MAX_LIMIT, int(cfg.get("limit") or DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        cfg["limit"] = DEFAULT_LIMIT
    try:
        cfg["min_year"] = int(cfg.get("min_year") or 0)
    except (TypeError, ValueError):
        cfg["min_year"] = 0
    try:
        cfg["max_year"] = int(cfg.get("max_year") or 0)
    except (TypeError, ValueError):
        cfg["max_year"] = 0
    if cfg.get("version_strategy") not in VERSION_STRATEGIES:
        cfg["version_strategy"] = STRATEGY_HIGHEST
    cfg["api_base"] = normalize_api_base(cfg.get("api_base"))
    cfg["auth_user"] = str(cfg.get("auth_user") or "").strip()
    cfg["auth_pass"] = str(cfg.get("auth_pass") or "")
    return cfg


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """保存配置（只落白名单字段）。"""
    cur = load_config()
    for key in cur:
        if key in cfg and cfg[key] is not None:
            cur[key] = cfg[key]
    cur["keywords"] = [str(k).strip() for k in (cur.get("keywords") or []) if str(k).strip()]
    cur["name_blacklist"] = [str(k).strip() for k in (cur.get("name_blacklist") or []) if str(k).strip()]
    cur["name_whitelist"] = [str(k).strip() for k in (cur.get("name_whitelist") or []) if str(k).strip()]
    cur["formats"] = [str(k).strip().lower() for k in (cur.get("formats") or []) if str(k).strip()]
    cur["api_base"] = normalize_api_base(cur.get("api_base"))
    cur["auth_user"] = str(cur.get("auth_user") or "").strip()
    cur["auth_pass"] = str(cur.get("auth_pass") or "")
    SettingsModel.set(_CONFIG_KEY, json.dumps(cur, ensure_ascii=False))
    return cur


def _load_state():
    try:
        raw = SettingsModel.get(_STATE_KEY, "") or ""
        if not raw:
            return
        data = json.loads(raw)
        if isinstance(data, dict):
            for k in ("last_scan", "last_total", "last_added", "last_results"):
                if k in data:
                    _state[k] = data[k]
    except Exception:
        logger.warning("恢复盘搜监控状态失败", exc_info=True)


def _save_state():
    try:
        SettingsModel.set(_STATE_KEY, json.dumps(
            {k: _state[k] for k in ("last_scan", "last_total", "last_added", "last_results")},
            ensure_ascii=False))
    except Exception:
        logger.warning("保存盘搜监控状态失败", exc_info=True)


_load_state()


def get_status() -> Dict[str, Any]:
    """当前配置 + 运行状态（给前端展示）。"""
    cfg = load_config()
    return {
        **cfg,
        **(_state if isinstance(_state, dict) else {}),
        "strategy_labels": STRATEGY_LABELS,
    }


def set_running(running: bool):
    """标记扫描是否在跑（前端展示用）。"""
    _state["running"] = bool(running)


def record_scan(total: int = 0, added: int = 0, results: Optional[List[Dict[str, Any]]] = None,
                error: str = ""):
    """写回一次扫描的结果统计（最近 50 条明细）。"""
    _state["last_scan"] = datetime.now().isoformat(timespec="seconds")
    _state["last_total"] = int(total or 0)
    _state["last_added"] = int(added or 0)
    if results is not None:
        _state["last_results"] = list(results)[:50]
    _state["error"] = str(error or "")[:300]
    _save_state()


def get_results() -> List[Dict[str, Any]]:
    """最近一次扫描结果明细。"""
    r = _state.get("last_results")
    return r if isinstance(r, list) else []


# ---------- 盘搜接口 ----------

def normalize_api_base(raw: Optional[str]) -> str:
    """把用户填的盘搜地址归一化（补 http://、去尾部 /、去 /api 之类多余后缀）。"""
    s = str(raw or "").strip()
    if not s:
        return DEFAULT_API_BASE
    if not re.match(r"^https?://", s, re.I):
        s = "http://" + s
    s = s.rstrip("/")
    # 用户可能填到 /api 或 /api/search，去掉后缀只留根
    s = re.sub(r"/api(/search)?$", "", s, flags=re.I)
    return s or DEFAULT_API_BASE


# token 缓存：{api_base: (token, 过期时间戳)}
_token_cache: Dict[str, Tuple[str, float]] = {}


def _get_token(api_base: str, user: str, password: str) -> str:
    """自建实例开了 AUTH_ENABLED 时，用用户名密码换 JWT token（带缓存）。"""
    if not user or not password:
        return ""
    cached = _token_cache.get(api_base)
    now = datetime.now().timestamp()
    if cached and cached[1] > now:
        return cached[0]
    try:
        resp = httpx.post(f"{api_base}/api/auth/login",
                          json={"username": user, "password": password},
                          timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT))
        if resp.status_code != 200:
            return ""
        data = resp.json() or {}
        token = str(data.get("token") or "").strip()
        if not token:
            return ""
        # 过期时间：expires_at 是 unix 秒；保守提前 5 分钟失效
        exp = float(data.get("expires_at") or 0) - 300
        _token_cache[api_base] = (token, exp if exp > now else now + 600)
        return token
    except Exception as e:
        logger.warning("盘搜登录失败 %s: %s", api_base, e)
        return ""


def _auth_headers(api_base: str, user: str, password: str) -> Dict[str, str]:
    token = _get_token(api_base, user, password)
    return {"Authorization": f"Bearer {token}"} if token else {}


def build_search_params(keyword: str, cfg: Optional[Dict[str, Any]] = None,
                        refresh: bool = False,
                        cloud_types: str = "115") -> Dict[str, Any]:
    """拼盘搜搜索参数（GET 方式，默认 cloud_types=115）。

    ⚠️ 刻意**不下发服务端 filter**：实测它按「标题文本 + 收录时间(datetime)」匹配，
    而本模块的年份/黑白名单语义是「作品年份 + 标题」，两者会打架
    （例如黑名单填 2025，服务端会把 2025 年收录的条目整批剔掉 → 误杀）。
    所有过滤一律本地做，语义才可控。

    :param cloud_types: "115"（默认，现有调用不变）/ "magnet"（磁力补集）
    """
    params: Dict[str, Any] = {
        "kw": keyword,
        "cloud_types": cloud_types or "115",
        "res": "merge",
        "src": "all",
    }
    if refresh:
        params["refresh"] = "true"
    return params


def search(keyword: str, api_base: str = DEFAULT_API_BASE,
           limit: int = DEFAULT_LIMIT, cfg: Optional[Dict[str, Any]] = None,
           refresh: bool = False, allow_empty: bool = False,
           cloud_types: str = "115") -> List[Dict[str, Any]]:
    """按关键词搜索，返回归一化后的候选列表。

    :param allow_empty: True 时允许空关键词（实测服务端 kg="" 返回全量最新收录，
                        「未配置关键词」的自动监控靠它跑全量）；默认 False 防误用。
    :param cloud_types: 网盘类型，逗号分隔多个（如 "115,quark,baidu"），
                        或单个 "115"（默认）/ "magnet"（磁力，走 _normalize_magnet）。
                        多 type 时合并结果，每条带 provider 字段。

    失败不抛异常，返回空列表并把错误写进 last_error（调用方按需展示）。
    """
    kw = (keyword or "").strip()
    if not kw and not allow_empty:
        return []
    cfg = cfg or {}
    base = normalize_api_base(api_base)
    url = f"{base}/api/search"
    headers = _auth_headers(base, str(cfg.get("auth_user") or ""),
                            str(cfg.get("auth_pass") or ""))
    # 归一化请求 type 列表（去空、去重、保序）
    req_types = [t.strip() for t in (cloud_types or "115").split(",") if t.strip()]
    if not req_types:
        req_types = ["115"]
    is_magnet = req_types == ["magnet"]
    # 发给服务端的 type 串（逗号拼接；盘搜支持）
    send_types = ",".join(req_types)
    try:
        resp = httpx.get(url, params=build_search_params(kw, cfg, refresh, send_types),
                         headers=headers,
                         timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT))
        if resp.status_code == 401:
            # token 可能过期 → 清缓存重试一次
            _token_cache.pop(base, None)
            headers = _auth_headers(base, str(cfg.get("auth_user") or ""),
                                    str(cfg.get("auth_pass") or ""))
            resp = httpx.get(url, params=build_search_params(kw, cfg, refresh, send_types),
                             headers=headers,
                             timeout=httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT))
        if resp.status_code != 200:
            _set_error(f"盘搜接口返回 {resp.status_code}")
            return []
        data = resp.json()
    except Exception as e:
        msg = str(e)
        if "timed out" in msg.lower() or "Timeout" in msg:
            msg = "连接超时，请检查盘搜地址是否可达（自建实例要填对内网 IP/端口）"
        elif "ConnectError" in type(e).__name__ or "refused" in msg.lower():
            msg = "连不上，请检查盘搜地址和端口是否正确"
        _set_error(f"盘搜接口请求失败: {msg}")
        logger.warning("盘搜接口请求失败 kw=%s base=%s: %s", kw, base, e)
        return []

    merged = (data.get("data") or {}).get("merged_by_type") or {}
    out: List[Dict[str, Any]] = []
    if is_magnet:
        for it in (merged.get("magnet") or []):
            if isinstance(it, dict):
                norm = _normalize_magnet(it)
                if norm:
                    out.append(norm)
    else:
        for ct in req_types:
            mapping = _CLOUD_PROVIDER_MAP.get(ct)
            if not mapping:
                continue  # 未接入的 type（如 mobile）跳过
            for it in (merged.get(ct) or []):
                if not isinstance(it, dict):
                    continue
                norm = _normalize_item(it, mapping)
                if norm:
                    out.append(norm)
    # 按收录时间倒序（新的在前），再截断
    out.sort(key=lambda x: (x.get("datetime") or ""), reverse=True)
    return out[:max(1, min(MAX_LIMIT, int(limit or DEFAULT_LIMIT)))]


def search_magnets(keyword: str, api_base: str = DEFAULT_API_BASE,
                   limit: int = MAX_LIMIT, cfg: Optional[Dict[str, Any]] = None,
                   refresh: bool = False) -> List[Dict[str, Any]]:
    """搜磁力链（磁力补集用）。返回 [{"url","info_hash","note","datetime","source","year"}]。"""
    return search(keyword, api_base=api_base, limit=limit, cfg=cfg, refresh=refresh,
                  cloud_types="magnet")


def _normalize_item(raw: Dict[str, Any],
                    mapping: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """把盘搜结果归一化成 {url, share_code, receive_code, note, datetime, source, year, provider}。

    :param mapping: 来自 _CLOUD_PROVIDER_MAP 的该网盘配置（url_re/pwd_re/provider）。
                    不传时按 115 处理（向后兼容单测/旧调用）。
    """
    if mapping is None:
        mapping = _CLOUD_PROVIDER_MAP["115"]
    url = str(raw.get("url") or "").strip()
    m = mapping["url_re"].search(url)
    if not m:
        return None
    share_code = m.group(1)
    receive_code = m.group(2) if m.lastindex and m.lastindex >= 2 else None
    if not receive_code:
        raw_pwd = str(raw.get("password") or "").strip()
        if raw_pwd:
            receive_code = raw_pwd
    if not receive_code:
        pm = mapping["pwd_re"].search(url)
        if pm:
            receive_code = pm.group(1)
    note = str(raw.get("note") or "").strip()
    return {
        "provider": mapping["provider"],
        "url": url,
        "share_code": share_code,
        "receive_code": receive_code,
        "note": note,
        "datetime": str(raw.get("datetime") or ""),
        "source": str(raw.get("source") or ""),
        "year": extract_year(note),
    }


def _normalize_magnet(raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """把盘搜磁力结果归一化成 {url, info_hash, note, datetime, source, year}。

    磁力条目字段实测只有 url/password/note/datetime/source 五个，
    没有 share_code；info_hash 从 xt=urn:btih: 提取，提取不到直接丢。
    """
    url = str(raw.get("url") or "").strip()
    m = _BTIH_RE.search(url)
    if not m:
        return None
    note = str(raw.get("note") or "").strip()
    return {
        "url": url,
        "info_hash": m.group(1).lower(),
        "note": note,
        "datetime": str(raw.get("datetime") or ""),
        "source": str(raw.get("source") or ""),
        "year": extract_year(note),
    }


def _set_error(msg: str):
    _state["error"] = str(msg or "")[:300]
    _save_state()


# ---------- 过滤 ----------

def extract_year(text: str) -> Optional[int]:
    """从标题描述里提取作品年份（取第一个 19xx/20xx）。提取不到返回 None。"""
    if not text:
        return None
    m = _YEAR_RE.search(text)
    if not m:
        return None
    try:
        y = int(m.group(0))
    except (TypeError, ValueError):
        return None
    if 1900 <= y <= 2100:
        return y
    return None


def has_video_ext(text: str) -> bool:
    """文本里是否含视频扩展名（用于「默认支持所有视频格式」判定）。"""
    if not text:
        return False
    low = text.lower()
    return any(ext in low for ext in VIDEO_EXT)


def filter_results(items: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按配置过滤候选：年份范围 + 名称黑白名单 + 视频格式。

    年份取不到时默认保留（不误杀）；黑名单命中排除；白名单填了则必须命中其一。
    """
    min_year = int(cfg.get("min_year") or 0)
    max_year = int(cfg.get("max_year") or 0)
    blacklist = [str(x).lower() for x in (cfg.get("name_blacklist") or []) if str(x).strip()]
    whitelist = [str(x).lower() for x in (cfg.get("name_whitelist") or []) if str(x).strip()]
    formats = [str(x).lower() for x in (cfg.get("formats") or []) if str(x).strip()]

    out: List[Dict[str, Any]] = []
    for it in items:
        note = it.get("note") or ""
        title = note.lower()

        # 年份过滤
        year = it.get("year")
        if year:
            if min_year and year < min_year:
                continue
            if max_year and year > max_year:
                continue

        # 名称黑名单
        if blacklist and any(b in title for b in blacklist):
            continue
        # 名称白名单（填了才生效）
        if whitelist and not any(w in title for w in whitelist):
            continue

        # 文件格式：formats 非空时按指定扩展名过滤；为空=所有视频格式。
        # 标题里看不出扩展名时保留（合集标题常不带格式，避免误杀）。
        if formats:
            low = title
            if any(f in low for f in formats):
                pass
            elif not has_video_ext(note):
                pass  # 无格式信息 → 保留
            else:
                continue  # 有格式但不匹配 → 排除

        out.append(it)
    return out


# ---------- 版本择优 ----------

# 杜比视界：Chrome/Edge 不支持 DV Profile 5 色彩空间，浏览器播放会偏色，
# 所以只要同集有非 DV 版本就一并保留（最多 2 版），保证网页端能播。
_DV_RE = re.compile(r"\bDV\b|DoVi|Dolby\s*Vision", re.I)


def _is_dv_quality(q: Any) -> bool:
    return bool(_DV_RE.search(str(q or "")))


def pick_versions(episode_map: Dict[Tuple[Any, Any], List[Dict[str, Any]]],
                  strategy: str = STRATEGY_HIGHEST) -> Dict[Tuple[Any, Any], List[Dict[str, Any]]]:
    """按策略为每一集挑版本。

    :param episode_map: {(season, episode): [候选文件, ...]}，候选文件需含
                        name/fid/size/quality_rank 字段。
    :param strategy: highest_quality / lowest_size / keep_both
    :return: 同样结构的 dict，只保留被选中的版本
    """
    out: Dict[Tuple[Any, Any], List[Dict[str, Any]]] = {}
    for key, cands in (episode_map or {}).items():
        if not cands:
            continue
        ranked = sorted(cands, key=lambda c: (-int(c.get("quality_rank") or 0),
                                              -int(c.get("size") or 0)))
        if strategy == STRATEGY_LOWEST:
            chosen = sorted(cands, key=lambda c: (int(c.get("size") or 0),
                                                  -int(c.get("quality_rank") or 0)))[:1]
        elif strategy == STRATEGY_KEEP_BOTH:
            chosen = ranked[:2]
        else:  # STRATEGY_HIGHEST
            chosen = ranked[:1]
            # 最优是 DV 时，额外带一个非 DV 版本（浏览器兼容）
            if chosen and _is_dv_quality(chosen[0].get("quality")):
                alt = next((c for c in ranked[1:]
                            if not _is_dv_quality(c.get("quality"))), None)
                if alt is not None:
                    chosen.append(alt)
        out[key] = chosen
    return out


def is_better(candidate: Dict[str, Any], existing: Dict[str, Any]) -> bool:
    """候选版本是否比媒体库已有的更优（画质优先，同画质比体积）。"""
    cq = int(candidate.get("quality_rank") or 0)
    eq = int(existing.get("quality_rank") or 0)
    if cq != eq:
        return cq > eq
    return int(candidate.get("size") or 0) > int(existing.get("size") or 0)
