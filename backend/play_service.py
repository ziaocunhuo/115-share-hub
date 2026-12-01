"""
302 播放服务 —— 让外部播放器（VLC / Infuse / Emby / dandanplay）通过本服务播放。

STRM 里写的是 /play/{link_id}/{file_name}，播放器请求时按三通道依次尝试，
全部走 share/downurl 直取（**不转存**，因此不会撞 errno 4200045 文件已接收）：

  ① 自己的永久分享  my_share_code → 直链
  ② 原始来源分享    share_code    → 直链
     （自己的分享被审核取消时，来源分享往往还活着）
  ③ 网盘文件        saved_file_id → 自动重建一个长期分享 → 直链
     （自己的分享和来源分享都被取消，但文件还在自己网盘里）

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
from typing import Optional, Dict, Any, List
from urllib.parse import unquote

from database import ShareLinkModel, SettingsModel

logger = logging.getLogger(__name__)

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
        try:
            _throttle()
            snap = client.get_share_info(share_code, receive_code or None, cid=cid)
        except Exception as e:
            logger.info(f"递归探查分享子目录失败 cid={cid}: {e}")
            continue
        if not snap.get("state"):
            continue
        for it in (snap.get("data") or {}).get("list") or []:
            name = it.get("n") or it.get("fn") or ""
            fid = str(it.get("fid") or "")
            if target_name and name == target_name and fid:
                return fid
            # 文件/目录判别：fc="1" 是文件，fc="0" 是目录。
            # 注意目录条目也带 fs/s（整个目录的总大小），不能用 fs/s 判别，
            # 否则目录会被当成文件而不进递归栈，目录分享就定位不到目标集。
            is_file = str(it.get("fc")) == "1"
            if loose and is_file and fid:
                if ep_target and _ep_key(name) == ep_target:
                    return fid
                if norm_target and _norm_name(name) == norm_target:
                    return fid
                if fallback is None:
                    fallback = fid
            sub = it.get("cid") or fid
            if sub and sub not in visited and not is_file:
                stack.append(sub)
    return fallback if loose else None


def resolve_play_url(client, link_id: int, file_name: Optional[str] = None,
                     user_agent: Optional[str] = None) -> Dict[str, Any]:
    """解析播放直链。返回 {"url": ..., "via": "share"|"pickcode"|"fid"}，失败抛异常。

    :param file_name: 目标文件名。目录分享时用它递归定位分享内的目标集，
                      只重存该集，避免整目录重存拿错 pickcode。
    :param user_agent: 播放器 UA。仅第④通道（自有网盘直链）用得上——
                       自有直链的 CDN 签名绑 UA，必须用播放器自己的 UA 签名。
    """
    link = ShareLinkModel.get(link_id)
    if not link:
        raise LookupError("记录不存在")
    if not client or not client.cookies:
        raise RuntimeError("115 未登录")
    target_name = file_name or link.get("file_name")
    saved_file_id = str(link.get("saved_file_id") or "")

    # ① 自己的永久分享直取（share/downurl，不转存）——首选通道。
    #    ⚠️ 不调 /share/receive，因此不会撞 errno 4200045（文件已接收）。
    #    源文件即使已从自己网盘删除，只要 my_share_code 对应的分享没被审核取消就能播。
    #    saved_file_id 就是该文件在自己网盘里的 fid，与分享内 fid 相同 → 可直接定位，
    #    省掉递归 snap 的多次接口调用（省请求就是省风控）。
    my_share_code = link.get("my_share_code")
    receive_code = link.get("my_receive_code") or ""
    if my_share_code:
        try:
            url = _share_direct_url(client, my_share_code, receive_code, target_name,
                                    direct_fid=saved_file_id)
            return {"url": url, "via": "share"}
        except Exception as e:
            logger.info("自己的分享直取失败: %s", e)

    # ② 原始来源分享直取——自己的分享被审核取消时，来源分享往往还活着。
    #    来源分享里的文件名是原始命名（'狂飙.S01E13.mp4'），与本地整理名不一致，
    #    所以用宽松匹配（集号 / 去噪标题）。来源分享的 fid 与自己网盘的 fid 不同，
    #    必须靠递归 snap 定位。
    src_code = link.get("share_code")
    src_rc = link.get("receive_code") or ""
    if src_code and src_code != my_share_code:
        try:
            url = _share_direct_url(client, src_code, src_rc, target_name, loose=True)
            return {"url": url, "via": "source_share"}
        except Exception as e:
            logger.info("来源分享直取失败: %s", e)

    # ③ 网盘文件重建分享：两个分享都被取消，但文件还在自己网盘里 →
    #    现场建一个长期分享再取直链（实测同样 206 可播）。
    if saved_file_id:
        try:
            url = _rebuild_share_url(client, saved_file_id, target_name)
            return {"url": url, "via": "rebuild_share"}
        except Exception as e:
            logger.info("重建分享取链失败: %s", e)

    # ④ 自有网盘文件直取：连建分享都被风控（errno 4200040）时的最后兜底。
    #    文件确实还在自己网盘里（saved_file_id 非空）→ 直接按 fid 取直链。
    #    ⚠️ 自有直链的 CDN 签名绑 UA，所以必须用播放器的 UA 去签名，
    #       否则播放器拿 403。分享全被取消的记录靠这条通道续命。
    if saved_file_id:
        try:
            _throttle()
            url = client.get_own_file_url(saved_file_id, user_agent=user_agent)
            return {"url": url, "via": "own_file"}
        except Exception as e:
            logger.info("自有网盘直取失败: %s", e)

    raise RuntimeError("取播放地址失败：分享已失效，且本地无可用取链通道")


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
                if f.get("fid") and str(f.get("fc")) == "1"]  # 只要文件，不要目录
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
