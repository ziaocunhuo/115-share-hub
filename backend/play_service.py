"""
302 播放服务 —— 让外部播放器（VLC / Infuse / Emby / dandanplay）通过本服务播放。

STRM 里写的是 /play/{link_id}/{file_name}，播放器请求时：
  ① 用记录里的 saved_pickcode 直接取直链 → 302（源文件还在时最快）
  ② 失败（源已删）→ 对自己的永久分享直取直链（share/downurl，不转存）：
     snap 定位分享内目标文件 fid → get_share_download_url 取带时效直链 → 302

⚠️ 关键：② 不调 /share/receive，因此不撞 errno 4200045（文件已接收）。
   源文件即使已从自己网盘删除，只要 my_share_code 对应的分享没被审核取消，
   就能播放。分享被审核取消（canceled）的记录才真的播不了。
"""
import logging
from typing import Optional, Dict, Any
from urllib.parse import unquote

from database import ShareLinkModel, SettingsModel

logger = logging.getLogger(__name__)


def _find_file_fid_in_share(client, share_code: str, receive_code: str,
                            target_name: Optional[str]) -> Optional[str]:
    """递归探查分享内容，定位名为 target_name 的文件 fid。

    目录分享时 get_share_info(cid="0") 顶层只返回目录条目，需把每个目录条目的
    fid/cid 当子目录再探（snap 接口 cid 参支持递归），直到找到目标文件。
    找不到返回 None（调用方再决定是否回退取第一个 fid）。
    """
    visited = set()
    stack = ["0"]
    while stack:
        cid = stack.pop()
        if cid in visited:
            continue
        visited.add(cid)
        try:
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
            sub = it.get("cid") or fid
            if sub and sub not in visited and not is_file:
                stack.append(sub)
    return None


def resolve_play_url(client, link_id: int, file_name: Optional[str] = None) -> Dict[str, Any]:
    """解析播放直链。返回 {"url": ..., "via": "pickcode"|"reshare"}，失败抛异常。

    :param file_name: 目标文件名。目录分享时用它递归定位分享内的目标集，
                      只重存该集，避免整目录重存拿错 pickcode。
    """
    link = ShareLinkModel.get(link_id)
    if not link:
        raise LookupError("记录不存在")
    if not client or not client.cookies:
        raise RuntimeError("115 未登录")
    target_name = file_name or link.get("file_name")

    # ① 用转存时的 pickcode 直接取（源文件还在时最快）
    pickcode = link.get("saved_pickcode")
    if pickcode:
        try:
            play = client.get_video_stream_url(pickcode)
            if play.get("url"):
                return {"url": play["url"], "via": "pickcode"}
        except Exception as e:
            logger.info("pickcode 取链失败，改用分享直取: %s", e)

    # ①-b 记录里有 saved_file_id（自己的网盘里文件还在）→ 按 fid 查 pickcode 取链。
    #     整理分享被违规监控取消后仍能播：文件本身在自己的网盘里，没被删。
    saved_file_id = link.get("saved_file_id")
    if saved_file_id:
        try:
            info = client.get_file_info(str(saved_file_id))
            pc = ((info.get("data") or [{}])[0] or {}).get("pick_code")
            if pc:
                play = client.get_video_stream_url(pc)
                if play.get("url"):
                    return {"url": play["url"], "via": "fid"}
        except Exception as e:
            logger.info("按 fid 取 pickcode 失败: %s", e)

    # ② 对分享内文件直取直链（不转存，绕过 errno 4200045）。
    #    源文件即使已从自己网盘删除，只要 my_share_code 对应的分享没被审核取消，
    #    share/downurl 就能返回带时效的直链（?t=过期时间戳），所以每次播放都动态取。
    my_share_code = link.get("my_share_code")
    if not my_share_code:
        raise RuntimeError("无有效分享，无法取播放地址")
    receive_code = link.get("my_receive_code") or ""

    # 目录分享：递归定位目标集 fid；单文件分享或定位失败则取顶层第一个文件 fid 兜底
    target_fid = _find_file_fid_in_share(client, my_share_code, receive_code, target_name)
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

    try:
        url = client.get_share_download_url(my_share_code, receive_code, target_fid)
    except Exception as e:
        raise RuntimeError(f"分享直取失败: {e}")
    return {"url": url, "via": "share"}


def build_play_url(base: str, link_id: int, file_name: str) -> str:
    from urllib.parse import quote
    return f"{base.rstrip('/')}/play/{link_id}/{quote(file_name or 'video.mp4')}"
