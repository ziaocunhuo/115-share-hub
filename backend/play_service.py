"""
302 播放服务 —— 让外部播放器（VLC / Infuse / Emby / dandanplay）通过本服务播放。

STRM 里写的是 /play/{link_id}/{file_name}，播放器请求时：
  ① 用记录里的 saved_pickcode 直接取直链 → 302
  ② 失败（转存文件已被清理）→ 走「分享重存」链路：
     用自己的永久分享码 snap 取 fid → 转存到一次性临时目录 →
     list_files 拿 pick_code → 取直链 → 302 → 后台清理临时文件
     （思路同 CloudMediaHub 的 reshare_then_302）

⚠️ 分享被审核取消（canceled）的记录无法重存，只能直链兜底。
"""
import logging
import time
from typing import Optional, Dict, Any
from urllib.parse import unquote

from database import ShareLinkModel, SettingsModel

logger = logging.getLogger(__name__)

TMP_PREFIX = "__play_tmp_"


def resolve_play_url(client, link_id: int) -> Dict[str, Any]:
    """解析播放直链。返回 {"url": ..., "via": "pickcode"|"reshare"}，失败抛异常。"""
    link = ShareLinkModel.get(link_id)
    if not link:
        raise LookupError("记录不存在")
    if not client or not client.cookies:
        raise RuntimeError("115 未登录")

    # ① 用转存时的 pickcode 直接取
    pickcode = link.get("saved_pickcode")
    if pickcode:
        try:
            play = client.get_video_stream_url(pickcode)
            if play.get("url"):
                return {"url": play["url"], "via": "pickcode"}
        except Exception as e:
            logger.info("pickcode 取链失败，尝试重存链路: %s", e)

    # ② 分享重存链路
    my_share_code = link.get("my_share_code")
    if not my_share_code:
        raise RuntimeError("无有效分享，无法取播放地址")
    receive_code = link.get("my_receive_code") or ""

    snap = client.get_share_info(my_share_code, receive_code or None)
    if not snap.get("state"):
        raise RuntimeError("分享已失效（可能被审核取消），无法取播放地址")
    files = (snap.get("data") or {}).get("list") or []
    fids = [str(f.get("fid")) for f in files if f.get("fid")]
    if not fids:
        raise RuntimeError("分享内容为空，无法取播放地址")

    # 一次性临时目录（建不了就直接转存到根目录，最后按 fid 删）
    # 2026-09-25 实测：webapi files/add 响应 data 为空（不带新目录 id），
    # 需要建完后从根目录列表按名字找回 fid
    tmp_cid = "0"
    made_dir = False
    tmp_dirname = f"{TMP_PREFIX}{int(time.time())}"
    try:
        mkdir = client.create_directory(tmp_dirname, "0")
        if mkdir.get("state"):
            d = mkdir.get("data") or {}
            tmp_cid = str(d.get("cid") or d.get("file_id") or d.get("fid") or "0")
            if tmp_cid == "0":
                # 响应不含目录 id —— 从根目录列表按名字找回
                root_listing = client.list_files(cid="0", offset=0, limit=100)
                for it in (root_listing.get("data") or []):
                    if it.get("n") == tmp_dirname and it.get("fid"):
                        tmp_cid = str(it.get("fid"))
                        made_dir = True
                        break
            else:
                made_dir = True
            logger.info(f"播放临时目录: cid={tmp_cid} (found_by_list={not d})")
        else:
            logger.warning(f"播放临时目录创建失败，转存到根目录: {mkdir}")
    except Exception:
        logger.exception("播放临时目录创建异常")

    # 分享内的目标文件名（用于在根目录兜底时精确匹配，防止拿错别人的 pc）
    target_names = {f.get("n") for f in files if f.get("n")}

    try:
        save = client.save_share_files(my_share_code, receive_code, fids, target_cid=tmp_cid)
        if not save.get("state") and save.get("errno") != 4200045:
            raise RuntimeError(f"重存失败: {save.get('error') or save.get('errno')}")

        # 115 转存是秒传，但元数据同步有几秒延迟，立即取直链会报
        # 「文件上传不完整」—— 轮询重试直到文件就绪（实测 2~10 秒内生效）
        time.sleep(1)
        pick_code = ""
        new_fids = []
        for attempt in range(4):
            listing = client.list_files(cid=tmp_cid, offset=0, limit=100)
            if listing.get("state"):
                for it in (listing.get("data") or []):
                    if not it.get("pc"):
                        continue
                    # 根目录兜底时按文件名精确匹配；临时目录内无需匹配
                    if tmp_cid == "0" and target_names and it.get("n") not in target_names:
                        continue
                    new_fids.append(str(it.get("fid")))
                    if not pick_code:
                        pick_code = it.get("pc")
            if pick_code:
                break
            logger.info(f"重存列表中尚未出现目标文件（第 {attempt + 1} 次），2s 后重试")
            time.sleep(2)
        if not pick_code:
            raise RuntimeError("重存后未找到文件 pick_code")

        # get_video_stream_url 失败时抛异常而非返回空 url，这里要捕获重试
        play = None
        last_err = ""
        for attempt in range(5):
            try:
                play = client.get_video_stream_url(pick_code)
            except Exception as e:
                play = None
                last_err = str(e)
                logger.info(f"重存后文件未就绪（第 {attempt + 1} 次）: {e}")
            if play and play.get("url"):
                break
            time.sleep(2.5)
        if not play or not play.get("url"):
            raise RuntimeError(f"重存后取直链失败（文件持续未就绪）: {last_err or '未知原因'}")
        return {"url": play["url"], "via": "reshare"}
    finally:
        # 清理临时目录内容（直链已拿到，不依赖文件存在）
        try:
            if made_dir:
                listing = client.list_files(cid=tmp_cid, offset=0, limit=100)
                fids_to_del = [str(it.get("fid")) for it in (listing.get("data") or []) if it.get("fid")]
                if fids_to_del:
                    client.delete_files(fids_to_del)
                client.delete_files([tmp_cid])  # 目录本体也删掉，避免空目录堆积
        except Exception:
            logger.exception("清理播放临时目录失败")


def build_play_url(base: str, link_id: int, file_name: str) -> str:
    from urllib.parse import quote
    return f"{base.rstrip('/')}/play/{link_id}/{quote(file_name or 'video.mp4')}"
