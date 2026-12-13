"""
302 播放服务 —— 让外部播放器（VLC / Infuse / Emby / dandanplay）通过本服务播放。

STRM 里写的是 /play/{link_id}/{file_name}，播放器请求时按四通道依次尝试，
全部走 share/downurl 直取（**不转存**，因此不会撞 errno 4200045 文件已接收）：

  ① 自己的永久分享  my_share_code → 直链
  ② 原始来源分享    share_code    → 直链
     （自己的分享被审核取消时，来源分享往往还活着）
  ③ 网盘文件        saved_file_id → 自动重建一个长期分享 → 直链
     （自己的分享和来源分享都被取消，但文件还在自己网盘里）
  ④ 自有网盘文件    saved_file_id → 直接取直链
     （连建分享都被风控时的最后兜底）

四条通道的**优先顺序**由全局开关 settings.play_source 决定（见 PLAY_SOURCE_CHANNELS）：
  auto     = 默认，①②③④（保持原有行为）
  original = 优先用「添加时的原链接」，即 ②①②③④
  mine     = 优先用「自己转存分享后的链接」，即 ①③④②

⚠️ 端点选择（2026-11-30 实测，重要）：
   115 的风控（errno 4200041「你已被限制接收」/ 4200040「你已被限制分享」）
   是**按端点分别限流**的。同一时刻 web/desktop/chrome 端点被限，
   但 **android/ios 端点仍然正常**，返回的直链签名正确（d=vip-xxx--1-0，实测 206 可播）。
   所以取直链一律走 android/ios，只有它们全失败才降级到 chrome/web。
   ——之前「全量播放 502」就是踩了这个坑：全用 chrome 端点，一撞风控就全军覆没。

⚠️ m115 通道（android/2.0/ufile/download）返回的 URL 会把 pickcode 塞进
   `?d=` 签名段，CDN 校验不过（403 invalid signature），因此播放一律走 share/downurl。
"""
import logging
import random
import string
import re
import threading
import time
from typing import Optional, Dict, Any, List, Callable
from urllib.parse import unquote, urlparse, parse_qs

from database import ShareLinkModel, SettingsModel

logger = logging.getLogger(__name__)


# ---- 直链缓存 + 并发请求合并（防风控核心） ----
# 背景：多人看同一集时，媒体库会并发发来多个 /play 请求。
# 如果每个请求都去 115 取一次直链，就是典型的「高频重复取链」→ 触发风控
# （4200041 限制接收 / 4200040 限制分享）。
#
# 业界做法（参考 MediaRelay 的 lru 缓存 + 请求合并、SmartStrm 的 302 直链）：
#   1. 直链缓存：同一 (link_id, 文件名, 通道, UA) 在有效期内复用同一条直链；
#   2. 请求合并（single-flight）：缓存未命中时，同一 key 只让第一个请求
#      真正去 115 取链，其余等待并复用它的结果，而不是各取一次。
#
# 安全前提：share/downurl 通道的直链 d=vip-<uid>--1-0、f= 为空 → **不绑 UA**，
# 跨播放器可复用（见 p115_client.get_own_file_url 的实测注释）。
# own_file 通道的直链绑 UA，所以缓存 key 里必须带 UA 哈希，不能跨播放器复用。
LINK_CACHE_TTL = 300            # 直链保守有效期（秒）；实际会按 URL 里的 t= 再收紧
LINK_CACHE_MAX = 500            # 缓存条目上限（超出淘汰最久未用的）
LINK_CACHE_SAFETY = 120         # 距直链自身过期时间的预留安全余量（秒）

_link_cache: Dict[str, tuple] = {}   # key -> (url, expires_at, last_hit)
_link_cache_lock = threading.Lock()
_link_stats = {"hit": 0, "miss": 0, "coalesced": 0}


def _cache_key(link_id: int, file_name: str, channel: str,
               user_agent: Optional[str]) -> str:
    """缓存键。own_file 通道绑 UA，必须把 UA 算进去；其它通道不绑 UA。"""
    ua = (user_agent or "") if channel == "own_file" else ""
    return f"{link_id}|{file_name or ''}|{channel}|{ua}"


def _url_expiry(url: str) -> Optional[float]:
    """从直链 URL 里解析自身过期时间戳（115 的 ?t= 参数，秒级）。

    解析不到返回 None（此时用 LINK_CACHE_TTL 兜底）。
    """
    try:
        q = parse_qs(urlparse(url).query)
        for k in ("t", "expires", "expire"):
            v = (q.get(k) or [""])[0]
            if v.isdigit():
                ts = int(v)
                # 兼容毫秒时间戳
                if ts > 10 ** 12:
                    ts //= 1000
                if ts > time.time() - 86400:   # 明显的过期时间才认
                    return float(ts)
    except Exception:
        pass
    return None


def _cache_get(key: str) -> Optional[str]:
    now = time.time()
    with _link_cache_lock:
        ent = _link_cache.get(key)
        if not ent:
            return None
        url, exp, _ = ent
        if exp <= now:
            _link_cache.pop(key, None)
            return None
        _link_cache[key] = (url, exp, now)
        _link_stats["hit"] += 1
        return url


def _cache_put(key: str, url: str):
    now = time.time()
    exp = now + LINK_CACHE_TTL
    own = _url_expiry(url)
    if own:
        # 直链自身到期时间更早 → 提前一点失效，避免把将过期的链给播放器
        exp = min(exp, own - LINK_CACHE_SAFETY)
    if exp <= now:
        return
    with _link_cache_lock:
        if len(_link_cache) >= LINK_CACHE_MAX:
            # 淘汰最久未用的 10%
            victims = sorted(_link_cache.items(), key=lambda kv: kv[1][2])[: max(1, LINK_CACHE_MAX // 10)]
            for k, _ in victims:
                _link_cache.pop(k, None)
        _link_cache[key] = (url, exp, now)


def _cache_clear():
    with _link_cache_lock:
        _link_cache.clear()
        for k in list(_link_stats):
            _link_stats[k] = 0


def cache_info() -> Dict[str, Any]:
    """直链缓存现状（前端面板展示）。"""
    now = time.time()
    with _link_cache_lock:
        live = [(k, v) for k, v in _link_cache.items() if v[1] > now]
        return {
            "entries": len(live),
            "max": LINK_CACHE_MAX,
            "ttl": LINK_CACHE_TTL,
            "hits": _link_stats["hit"],
            "misses": _link_stats["miss"],
            "coalesced": _link_stats["coalesced"],
            "saved_calls": _link_stats["hit"] + _link_stats["coalesced"],
            "items": [
                {
                    "key": k.split("|", 1)[0],
                    "file": k.split("|")[1] if "|" in k else "",
                    "expires_in": int(v[1] - now),
                }
                for k, v in sorted(live, key=lambda kv: kv[1][1])[:30]
            ],
        }


class _SingleFlight:
    """同一 key 的并发请求合并：只有第一个真正执行，其余等待复用结果。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._inflight: Dict[str, List] = {}

    def run(self, key: str, fn: Callable[[], Any]) -> Any:
        with self._lock:
            slot = self._inflight.get(key)
            if slot is not None:
                # 已有请求在飞：挂到它的结果上等
                event, box = slot[0], slot[1]
            else:
                event, box = None, None

        if slot is not None:
            event.wait(timeout=60)
            if box and box.get("ok"):
                _link_stats["coalesced"] += 1
                res = dict(box["value"])
                res["coalesced"] = True
                return res
            # 领头请求失败 → 自己也去取一次（失败重试，不当死缓）
            return fn()

        event = threading.Event()
        box: Dict[str, Any] = {}
        with self._lock:
            self._inflight[key] = (event, box)
        try:
            value = fn()
            box["ok"] = True
            box["value"] = value
            return value
        except Exception as e:
            box["ok"] = False
            box["error"] = e
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            event.set()


_single_flight = _SingleFlight()

# ---- 全局限流 ----
# 115 对 share/downurl、取直链、建分享都很敏感：并发一多就返回 errno 4200041
# 「你已被限制接收」/「你已被限制分享」，整个播放链路全挂。
# 所以所有对外取直链的动作都走同一个信号量 + 最小间隔。
_rate_lock = threading.Lock()
_rate_last = [0.0]
MIN_CALL_INTERVAL = 0.35  # 两次取链请求之间的最小间隔（秒）


def _throttle():
    """全局串行 + 最小间隔，控制对 115 接口的请求频率。"""
    with _rate_lock:
        now = time.time()
        wait = MIN_CALL_INTERVAL - (now - _rate_last[0])
        if wait > 0:
            time.sleep(wait)
        _rate_last[0] = time.time()


# 重建分享：全局串行 + 最小间隔 + 分享码缓存（分享码长期有效，直链每次现取）
_rebuild_lock = threading.Lock()
_rebuild_last_ts = [0.0]
_rebuild_cache: Dict[str, tuple] = {}
REBUILD_MIN_INTERVAL = 3.0

# 画质标签等噪声，宽松匹配时忽略
_NOISE_CHARS = re.compile(r"[\s\.\-_\[\]【】()（）【】]|4K|UHD|HD|BluRay|BDRip|WEB-?DL|WEBRip|HDR|DV|SDR|DTS|HEVC|AVC|x26[45]|10\s*bit|DoVi|AAC|FLAC|TrueHD|Atmos|TrueHD", re.I)
# 集号 S01E03 / 第3集
_EP_RE = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})|第(\d{1,4})[集话話]")

# ---- 播放来源开关（全局，存 settings 表） ----
PLAY_SOURCE_AUTO = "auto"
PLAY_SOURCE_ORIGINAL = "original"   # 优先用「添加时的原链接」
PLAY_SOURCE_MINE = "mine"           # 优先用「自己转存分享后的链接」
PLAY_SOURCES = (PLAY_SOURCE_AUTO, PLAY_SOURCE_ORIGINAL, PLAY_SOURCE_MINE)
DEFAULT_PLAY_SOURCE = PLAY_SOURCE_AUTO

# 各来源对应的四通道优先顺序
PLAY_SOURCE_CHANNELS = {
    PLAY_SOURCE_AUTO: ("share", "source_share", "rebuild_share", "own_file"),
    PLAY_SOURCE_ORIGINAL: ("source_share", "share", "rebuild_share", "own_file"),
    PLAY_SOURCE_MINE: ("share", "rebuild_share", "own_file", "source_share"),
}

PLAY_SOURCE_LABELS = {
    PLAY_SOURCE_AUTO: "自动（按可用性依次尝试）",
    PLAY_SOURCE_ORIGINAL: "添加时的原链接",
    PLAY_SOURCE_MINE: "自己转存分享后的链接",
}


def get_play_source() -> str:
    """读当前播放来源开关；非法值回落到 auto。"""
    raw = (SettingsModel.get("play_source", "") or "").strip().lower()
    return raw if raw in PLAY_SOURCES else DEFAULT_PLAY_SOURCE


def set_play_source(source: str) -> str:
    """保存播放来源开关（只接受合法值）。"""
    src = (source or "").strip().lower()
    if src not in PLAY_SOURCES:
        raise ValueError("播放来源必须是 auto / original / mine")
    SettingsModel.set("play_source", src)
    return src


def _norm_name(name: str) -> str:
    """归一化文件名用于宽松匹配：去扩展名、去画质标签、去标点空格。"""
    n = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", name or "")
    return _NOISE_CHARS.sub("", n).lower()


def _ep_key(name: str) -> Optional[str]:
    """提取集号键，如 's1e3' / 'e3'；没有则 None。数字归一化，'S01E3' 与 'S1E03' 等价。"""
    m = _EP_RE.search(name or "")
    if not m:
        return None
    if m.group(3):
        return f"e{int(m.group(3))}"
    return f"s{int(m.group(1))}e{int(m.group(2))}"


_VIDEO_EXT = ".mp4 .mkv .avi .ts .m2ts .mov .wmv .flv .iso .strm".split()


def _is_video_name(name: str) -> bool:
    return ("." + name.rsplit(".", 1)[-1].lower() if "." in name else "") in _VIDEO_EXT


def _find_file_fid_in_share(client, share_code: str, receive_code: str,
                            target_name: Optional[str],
                            loose: bool = False) -> Optional[str]:
    """递归探查分享内容，定位名为 target_name 的文件 fid。

    目录分享时 get_share_info(cid="0") 顶层只返回目录条目，需把每个目录条目的
    fid/cid 当子目录再探（snap 接口 cid 参支持递归），直到找到目标文件。
    找不到返回 None（调用方再决定是否回退取第一个 fid）。

    :param loose: True 时放宽匹配——来源分享里的文件名常是原始命名
                  （如 '狂飙.S01E13.mp4'），与本地整理名（'狂飙 (Unknown) S01E13.mp4'）
                  不一致，此时按「集号」或「去噪后标题」匹配。
    """
    visited = set()
    stack = ["0"]
    fallback: Optional[str] = None
    ep_target = _ep_key(target_name or "") if (loose and target_name) else None
    norm_target = _norm_name(target_name or "") if (loose and target_name) else ""
    while stack:
        cid = stack.pop()
        if cid in visited:
            continue
        visited.add(cid)
        # 分页：单页上限 115 条，整包分享的 Season 目录常有 300+ 条目
        # （实测「Season 1」371 条）。只看第一页会把 E39 之后的集全部漏掉，
        # loose 模式随后回退到「第一个视频」→ 上百集全播成第 1 集。
        offset = 0
        while True:
            try:
                _throttle()
                snap = client.get_share_info(share_code, receive_code or None,
                                             cid=cid, offset=offset)
            except Exception as e:
                logger.info(f"递归探查分享子目录失败 cid={cid}: {e}")
                break
            if not snap.get("state"):
                break
            data = snap.get("data") or {}
            page = data.get("list") or []
            for it in page:
                name = it.get("n") or it.get("fn") or ""
                fid = str(it.get("fid") or "")
                if target_name and name == target_name and fid:
                    return fid
                # 文件/目录判别：fc="1" 是文件，fc="0" 是目录。
                # 注意目录条目也带 fs/s（整个目录的总大小），不能用 fs/s 判别，
                # 否则目录会被当成文件而不进递归栈，目录分享就定位不到目标集。
                is_file = str(it.get("fc")) == "1"
                # 宽松模式的兜底只能取**视频**文件：整理过的分享根目录常放
                # season02-poster.jpg / background.jpg，取第一个文件会把播放
                # 302 到一张海报（实测踩过）。
                video = is_file and _is_video_name(name)
                if loose and video and fid:
                    if ep_target and _ep_key(name) == ep_target:
                        return fid
                    if norm_target and _norm_name(name) == norm_target:
                        return fid
                    if fallback is None:
                        fallback = fid
                sub = it.get("cid") or fid
                if sub and sub not in visited and not is_file:
                    stack.append(sub)
            total = int(data.get("count") or 0)
            offset += len(page)
            if not page or (total and offset >= total):
                break
    return fallback if loose else None


def resolve_play_url(client, link_id: int, file_name: Optional[str] = None,
                     user_agent: Optional[str] = None,
                     media_id: Optional[int] = None,
                     override_source: Optional[str] = None) -> Dict[str, Any]:
    """解析播放直链。返回 {"url": ..., "via": "share"|"source_share"|"rebuild_share"|"own_file"}，失败抛异常。

    四条通道按优先级依次尝试（见 PLAY_SOURCE_CHANNELS）：
      share        ① 自己的永久分享直取（不转存，不撞 4200045）
      source_share ② 原始来源分享直取（自己的分享被审核取消时往往还活着）
      rebuild_share③ 网盘文件现场重建长期分享再取直链
      own_file     ④ 自有网盘文件直取（最后兜底）

    来源优先级（高 → 低）：
      1. override_source（本次调用指定）
      2. media_items.play_source（单条媒体设置，空/auto = 未设置）
      3. 全局 settings.play_source

    :param file_name: 目标文件名。目录分享时用它递归定位分享内的目标集，
                      只重存该集，避免整目录重存拿错 pickcode。
    :param user_agent: 播放器 UA。仅第④通道（自有网盘直链）用得上——
                       自有直链的 CDN 签名绑 UA，必须用播放器自己的 UA 签名。
    :param media_id: 媒体库条目 id，用于读取该条目自己的 play_source。
    :param override_source: 本次强制指定来源（auto/original/mine）。
    """
    link = ShareLinkModel.get(link_id)
    if not link:
        raise LookupError("记录不存在")
    if not client or not client.cookies:
        raise RuntimeError("115 未登录")
    target_name = file_name or link.get("file_name")
    saved_file_id = str(link.get("saved_file_id") or "")

    my_share_code = link.get("my_share_code")
    receive_code = link.get("my_receive_code") or ""
    src_code = link.get("share_code")
    src_rc = link.get("receive_code") or ""
    # 不转存（linked）行：来源分享里目标文件的精确 fid，存于 source_file_id。
    # 有了它通道②可直接取链，跳过对大分享的递归翻页定位——既秒级命中，
    # 又避免 115 某些分享 count 不准导致的"只扫第一页→漏集→fallback 播第1集"。
    src_fid = (link.get("source_file_id") or "").strip()

    def _try_share():
        """① 自己的永久分享直取。saved_file_id 就是该文件在自己网盘里的 fid，
        与分享内 fid 相同 → 可直接定位，省掉递归 snap 的多次接口调用（省请求就是省风控）。"""
        url = _share_direct_url(client, my_share_code, receive_code, target_name,
                                direct_fid=saved_file_id)
        return {"url": url, "via": "share"}

    def _try_source_share():
        """② 原始来源分享直取。来源分享里的文件名是原始命名（'狂飙.S01E13.mp4'），
        与本地整理名不一致，所以用宽松匹配（集号 / 去噪标题）。
        若存了 source_file_id（不转存导入行），直接当 fid 取链，跳过递归定位。"""
        url = _share_direct_url(client, src_code, src_rc, target_name,
                                loose=True, direct_fid=src_fid or "")
        return {"url": url, "via": "source_share"}

    def _try_rebuild_share():
        """③ 网盘文件重建分享：两个分享都被取消，但文件还在自己网盘里。"""
        url = _rebuild_share_url(client, saved_file_id, target_name)
        return {"url": url, "via": "rebuild_share"}

    def _try_own_file():
        """④ 自有网盘文件直取：连建分享都被风控（errno 4200040）时的最后兜底。
        ⚠️ 自有直链的 CDN 签名绑 UA，所以必须用播放器的 UA 去签名。"""
        _throttle()
        url = client.get_own_file_url(saved_file_id, user_agent=user_agent)
        return {"url": url, "via": "own_file"}

    handlers = {
        "share": (_try_share, bool(my_share_code)),
        "source_share": (_try_source_share,
                         bool(src_code) and src_code != my_share_code),
        "rebuild_share": (_try_rebuild_share, bool(saved_file_id)),
        "own_file": (_try_own_file, bool(saved_file_id)),
    }

    source = _resolve_source_for(link_id, media_id, override_source)
    order = PLAY_SOURCE_CHANNELS.get(source, PLAY_SOURCE_CHANNELS[PLAY_SOURCE_AUTO])
    cache_enabled = _link_cache_enabled()
    for channel in order:
        fn, available = handlers[channel]
        if not available:
            continue

        def _fetch(_fn=fn, _channel=channel):
            return _fn()

        # 缓存命中 → 直接返回，完全不碰 115（多人同播只算一次取链）
        if cache_enabled:
            key = _cache_key(link_id, target_name or "", channel, user_agent)
            cached = _cache_get(key)
            if cached:
                logger.info("播放 link=%s media=%s 来源=%s 命中通道=%s（缓存）",
                            link_id, media_id, source, channel)
                return {"url": cached, "via": channel, "cached": True}

        try:
            if cache_enabled:
                # 未命中 → 请求合并：并发同 key 只让第一个真去取链
                k = _cache_key(link_id, target_name or "", channel, user_agent)
                _link_stats["miss"] += 1
                result = _single_flight.run(k, _fetch)
                url = (result or {}).get("url") or ""
                if url:
                    _cache_put(k, url)
                    if result.get("coalesced"):
                        logger.info("播放 link=%s media=%s 来源=%s 命中通道=%s（复用并发请求）",
                                    link_id, media_id, source, channel)
                    else:
                        logger.info("播放 link=%s media=%s 来源=%s 命中通道=%s",
                                    link_id, media_id, source, channel)
                return {**result, "via": channel}
            result = fn()
            logger.info("播放 link=%s media=%s 来源=%s 命中通道=%s",
                        link_id, media_id, source, result.get("via"))
            return result
        except Exception as e:
            logger.info("播放通道 %s 失败（来源=%s）: %s", channel, source, e)

    raise RuntimeError("取播放地址失败：分享已失效，且本地无可用取链通道")


def _link_cache_enabled() -> bool:
    """直链缓存开关（settings.play_cache_enabled，默认开）。"""
    return (SettingsModel.get("play_cache_enabled", "1") or "1").strip() != "0"


def _resolve_source_for(link_id: int, media_id: Optional[int],
                        override_source: Optional[str]) -> str:
    """解析生效的播放来源：本次指定 > 媒体条目设置 > 全局设置。"""
    for cand in (override_source, _media_play_source(media_id, link_id)):
        v = (cand or "").strip().lower()
        if v in PLAY_SOURCES and v != PLAY_SOURCE_AUTO:
            return v
    return get_play_source()


def _media_play_source(media_id: Optional[int], link_id: Optional[int]) -> str:
    """读媒体条目上的 play_source 覆盖值；没设置返回空串。"""
    try:
        from database import MediaModel
        item = None
        if media_id:
            item = MediaModel.get(int(media_id))
        elif link_id:
            item = MediaModel.find_by_source_link(int(link_id))
        if not item:
            return ""
        return (item.get("play_source") or "").strip().lower()
    except Exception:
        return ""


def _share_direct_url(client, my_share_code: str, receive_code: str,
                      target_name: Optional[str], loose: bool = False,
                      direct_fid: str = "") -> str:
    """对分享内文件直取直链（不转存，绕过 errno 4200045）。

    :param direct_fid: 已知的目标 fid（自己网盘里的 fid 与分享内 fid 相同），
                       传了就直接用它，跳过递归探查。
    目录分享：递归定位目标集 fid；单文件分享或定位失败则取顶层第一个文件 fid 兜底。
    """
    target_fid = direct_fid or ""
    if not target_fid:
        target_fid = _find_file_fid_in_share(client, my_share_code, receive_code,
                                              target_name, loose=loose) or ""
    if not target_fid:
        snap = client.get_share_info(my_share_code, receive_code or None)
        if not snap.get("state"):
            raise RuntimeError("分享已失效（可能被审核取消），无法取播放地址")
        files = (snap.get("data") or {}).get("list") or []
        fids = [str(f.get("fid")) for f in files
                if f.get("fid") and str(f.get("fc")) == "1"
                and _is_video_name(f.get("n") or f.get("fn") or "")]  # 只要视频文件
        if not fids:
            raise RuntimeError("分享内容为空或全是目录，无法取播放地址")
        target_fid = fids[0]
    _throttle()
    return client.get_share_download_url(my_share_code, receive_code, target_fid)


def _rebuild_share_url(client, file_id: str, target_name: Optional[str]) -> str:
    """文件还在自己网盘里，但两个分享都被取消 → 现场重建长期分享再取直链。

    ⚠️ 建分享/取直链是高频敏感操作，115 会风控（errno 4200041「你已被限制接收」、
    「你已被限制分享」）。所以：
      - 每个 fid 只建一次分享，分享码长期缓存（直链每次现取，因为直链有时效）；
      - 全局串行 + 最小间隔，避免并发轰炸把账号搞进风控。
    """
    fid = str(file_id)
    with _rebuild_lock:
        cached = _rebuild_cache.get(fid)
        if cached:
            sc, pwd = cached
        else:
            now = time.time()
            elapsed = now - _rebuild_last_ts[0]
            if elapsed < REBUILD_MIN_INTERVAL:
                time.sleep(REBUILD_MIN_INTERVAL - elapsed)
            sc, pwd = _do_rebuild_share(client, fid)
            _rebuild_last_ts[0] = time.time()
            _rebuild_cache[fid] = (sc, pwd)
    _throttle()
    return client.get_share_download_url(sc, pwd, fid)


def _do_rebuild_share(client, fid: str):
    """为一个 fid 建长期分享，返回 (share_code, receive_code)。"""
    sh = client.create_share([fid], share_duration=-1)
    if not sh.get("state"):
        raise RuntimeError(f"重建分享失败: {sh.get('error') or sh}")
    sc = (sh.get("data") or {}).get("share_code")
    if not sc:
        raise RuntimeError("重建分享未返回分享码")
    pwd = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    try:
        client.update_share(sc, receive_code=pwd, share_duration=-1, auto_fill_recvcode=1)
    except Exception as e:
        logger.warning("重建分享设置访问码失败: %s", e)
    return sc, pwd


def build_play_url(base: str, link_id: int, file_name: str) -> str:
    from urllib.parse import quote
    return f"{base.rstrip('/')}/play/{link_id}/{quote(file_name or 'video.mp4')}"
