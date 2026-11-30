"""
任务处理服务 - 处理转存、分享、审核检查、STRM生成等后台任务
"""
import asyncio
import os
import time
import json
import string
import random
import socket
import logging
import threading
from collections import defaultdict
from typing import Optional, Dict, Any, List
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from config import STRM_DIR, AUDIT_CHECK_INTERVAL, CLEANUP_AFTER_SHARE, SHARE_PASSWORD, APP_PORT
from database import ShareLinkModel, TaskModel, SettingsModel, MediaModel, file_fingerprint
from p115_client import P115Client
import p115_client
from ai_service import regex_parse
import library_service

# 防风控：每条链接处理（转存+分享）之间的间隔（秒），「一点点生成分享」
SHARE_LINK_INTERVAL = float(os.getenv("SHARE_LINK_INTERVAL", "3"))

# STRM 上传到 115 的重试：115 的 initupload.php 连发时返回 401（限流），
# 间隔几秒重试即可恢复。重试次数与退避基数都可 env 覆盖。
STRM_UPLOAD_RETRIES = int(os.getenv("STRM_UPLOAD_RETRIES", "4"))
STRM_UPLOAD_RETRY_DELAY = float(os.getenv("STRM_UPLOAD_RETRY_DELAY", "3"))

# STRM 自动巡检周期（秒）：比对本地 STRM 与 115 媒体库，缺失的自动补传。
STRM_SYNC_INTERVAL = int(os.getenv("STRM_SYNC_INTERVAL", "600"))
# 启动后延迟多少秒再跑第一轮（避开启动期的其它 115 请求）
STRM_SYNC_START_DELAY = int(os.getenv("STRM_SYNC_START_DELAY", "60"))

# 建目录互斥锁：并发整理时同名目录只建一份
_ensure_dir_lock = threading.Lock()

# STRM 巡检互斥锁：后台定时巡检与手动触发不能同时跑（115 上传有频率限制）
_strm_sync_lock = threading.Lock()


def _upload_ok(resp: Any) -> bool:
    """判断 115 上传响应是否成功。

    p115client 有两种成功形态：
      真上传：{"state": true, "data": {"file_id":..., "pick_code":...}}
      秒传  ：{"state": true, "reuse": true, "pickcode":..., "data": {...}}
    两者都有 state=True，用它判定即可。
    """
    return isinstance(resp, dict) and bool(resp.get("state"))


def _find_dir(client, parent_cid: str, name: str) -> Optional[str]:
    """在 parent_cid 下找名为 name 的子目录，返回 cid（没有则 None）。"""
    try:
        for it in client.list_all_files(parent_cid):
            if "cid" in it and "fid" not in it and \
                    (it.get("n") or it.get("name")) == name:
                return str(it.get("cid"))
    except Exception:
        logger.exception("查找已存在目录失败: %s", name)
    return None


# 配置日志（Windows 兼容：/tmp 不存在时落到 data 目录）
def _log_path() -> str:
    return str(Path(__file__).resolve().parent / "data" / "task_service.log")
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(_log_path(), encoding="utf-8"),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


class TaskService:
    """任务处理服务"""
    
    def __init__(self):
        self.client: Optional[P115Client] = None
        self.running = False
    
    def init_client(self):
        """初始化115客户端"""
        cookies = P115Client.load_cookies()
        if cookies:
            self.client = P115Client(cookies)
            return True
        return False

    @staticmethod
    def _cleanup_after_share() -> bool:
        """运行时是否删源：优先 settings.cleanup_after_share，未设则用 config 默认。

        默认不删源——删源后播放重存必撞 115 errno 4200045，源一删就永远播不了。
        """
        v = (SettingsModel.get("cleanup_after_share") or "").strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
        return CLEANUP_AFTER_SHARE
    
    async def process_share_links(self, task_id: int, links: List[Dict[str, str]],
                                  target_cid: Optional[str] = None,
                                  library_cid: Optional[str] = None,
                                  share_as_folder: bool = True):
        """处理分享链接：转存到 A -> 刮削整理到 B -> 分享 -> 审核 -> 生成STRM -> 删除转存文件

        :param target_cid: 转存目标目录 A 的 cid（默认根目录 0）
        :param library_cid: 整理目标目录 B 的 cid。为空则跳过刮削整理（旧行为，转存后直接分享原文件）
        :param share_as_folder: True=按作品整目录分享（多集只产生一条分享，预审剔除违规集）；
                                False=逐文件分享（旧行为）。library_cid 为空时自动退化为逐文件。
        """
        if not self.client:
            TaskModel.update(task_id, status="failed", message="未登录115账号")
            return
        
        total = len(links)
        TaskModel.update(task_id, status="running", total=total, progress=0)
        
        success_count = 0
        fail_count = 0
        skip_count = 0
        
        for idx, link_info in enumerate(links):
            try:
                TaskModel.update(task_id, progress=idx, message=f"处理第 {idx+1}/{total} 个链接")
                
                original_link = link_info["original_link"]
                share_code = link_info.get("share_code")
                receive_code = link_info.get("receive_code")
                
                # 1. 获取分享信息
                try:
                    logger.info(f"Processing link: share_code={share_code}, receive_code={receive_code}")
                    share_info = self.client.get_share_info(share_code, receive_code)
                    logger.info(f"get_share_info response: {share_info}")
                    if not share_info.get("state"):
                        error_msg = share_info.get("message", "获取分享信息失败")
                        logger.error(f"获取分享信息失败: {error_msg}, share_code={share_code}, receive_code={receive_code}")
                        fail_count += 1
                        continue
                except Exception as e:
                    logger.error(f"get_share_info exception: {str(e)}", exc_info=True)
                    fail_count += 1
                    continue
                
                # 提取文件信息 - 115 API返回结构: data.list 包含文件列表
                data = share_info.get("data", {})
                share_info_detail = data.get("shareinfo", {})
                files = data.get("list", [])
                
                if not files:
                    fail_count += 1
                    continue
                
                first_file = files[0]
                # 115 API字段映射: n=文件名, s=文件大小, fid=文件ID, ico=文件类型, sha=SHA1
                file_name = first_file.get("n", "")
                file_size = first_file.get("s", 0)
                file_type = first_file.get("ico", "")
                file_sha = (first_file.get("sha") or "").strip().upper()
                file_fp = file_fingerprint(file_name, file_size)
                share_title = share_info_detail.get("share_title", file_name)

                # 2. 去重记忆：按指纹比对历史记录，处理过的/违规过的不再转存分享
                history = ShareLinkModel.find_history(file_fp, file_sha or None)
                if history:
                    is_violation = history.get("audit_status") == "failed" or history.get("status") == "canceled"
                    if history.get("status") == "skipped":
                        # 之前已为同一文件生成过"跳过"记录，不重复入库
                        logger.info(f"重复跳过（关联 #{history['id']}）: {file_name}")
                        skip_count += 1
                        continue
                    if is_violation:
                        logger.warning(f"违规记录文件，跳过转存（关联 #{history['id']}）: {file_name}")
                        ShareLinkModel.create(
                            original_link=original_link,
                            share_code=share_code,
                            receive_code=receive_code,
                            file_name=share_title or file_name,
                            file_size=file_size,
                            file_type=file_type,
                            file_fp=file_fp,
                            file_sha=file_sha,
                            notes=f"有违规记录（关联 #{history['id']}），已自动跳过"
                        )
                        skip_count += 1
                        continue
                    if history.get("status") in ("shared", "completed", "saved"):
                        logger.info(f"已处理过的文件，跳过转存（关联 #{history['id']}）: {file_name}")
                        skip_id = ShareLinkModel.create(
                            original_link=original_link,
                            share_code=share_code,
                            receive_code=receive_code,
                            file_name=share_title or file_name,
                            file_size=file_size,
                            file_type=file_type,
                            file_fp=file_fp,
                            file_sha=file_sha,
                            notes=f"已处理过（关联 #{history['id']}），自动跳过"
                        )
                        # 复用之前的分享链接和提取码，方便直接查看
                        ShareLinkModel.update(
                            skip_id,
                            status="skipped",
                            my_share_code=history.get("my_share_code"),
                            my_share_link=history.get("my_share_link"),
                            my_receive_code=history.get("my_receive_code"),
                            audit_status=history.get("audit_status"),
                            strm_path=history.get("strm_path")
                        )
                        skip_count += 1
                        continue

                # 3. 创建数据库记录
                link_id = ShareLinkModel.create(
                    original_link=original_link,
                    share_code=share_code,
                    receive_code=receive_code,
                    file_name=share_title or file_name,
                    file_size=file_size,
                    file_type=file_type,
                    file_fp=file_fp,
                    file_sha=file_sha
                )
                
                # 获取转存后的文件：115 转存结果不固定——单文件可能直接落在目标目录顶层，
                # 也可能被还原成一个子文件夹（内含视频+字幕），且真实文件名常与 snap 返回的
                # n 不同。所以不能按 name+size 反查，改用「转存前后顶层 diff + 递归扫视频」。
                # 注意：before 快照必须在 save_share_files 之前拍，否则快转存/小文件落盘
                # 早于快照，after 与 before 无差异会 Resolved 0。
                search_cid = target_cid or "0"
                before_ids = self._top_ids(search_cid)

                # 3. 转存文件 - 使用fid字段，支持指定目标目录
                file_ids = [str(f.get("fid")) for f in files]
                logger.info(f"Saving files with file_ids: {file_ids}, target_cid: {target_cid}")
                save_result = self.client.save_share_files(share_code, receive_code, file_ids, target_cid=search_cid)
                logger.info(f"save_share_files response: {save_result}")

                # 检查是否成功或文件已存在
                if not save_result.get("state"):
                    errno = save_result.get("errno")
                    if errno == 4200045:  # 文件已接收，无需重复接收
                        logger.info(f"文件已存在于网盘中，继续处理流程")
                    else:
                        logger.error(f"转存文件失败: {save_result}")
                        ShareLinkModel.update(link_id, status="failed")
                        fail_count += 1
                        continue

                time.sleep(2)  # 等待转存落盘（大文件较慢）
                videos = self._resolve_saved_videos(search_cid, before_ids)
                logger.info(f"Resolved {len(videos)} saved video(s) for link {share_code}")

                if not videos:
                    logger.error(f"未找到转存的视频文件: file_name={file_name}")
                    ShareLinkModel.update(link_id, status="failed")
                    fail_count += 1
                    continue

                # ---- 阶段一：逐集建库 + 识别整理 + 取 pickcode ----
                items: List[Dict[str, Any]] = []  # 每集一条，供阶段二分组/分享
                for vi, v in enumerate(videos):
                    try:
                        v_name = v["name"]
                        v_fid = str(v["fid"])
                        v_size = v.get("size", 0)
                        v_sha = v.get("sha") or ""
                        # 第一个视频复用已建的 link_id 行；文件夹分享的其余视频各新建一行
                        if vi == 0:
                            cur_id = link_id
                        else:
                            cur_id = ShareLinkModel.create(
                                original_link=original_link, share_code=share_code,
                                receive_code=receive_code, file_name=v_name,
                                file_size=v_size,
                                file_fp=file_fingerprint(v_name, v_size),
                                file_sha=v_sha or None)
                        TaskModel.update(
                            task_id,
                            message=f"处理 {idx+1}/{total} 第{vi+1}/{len(videos)}个: {v_name[:30]}")
                        ShareLinkModel.update(cur_id, status="saved", saved_file_id=v_fid)

                        # 刮削识别 + 整理到目录 B（library_cid 为空则跳过，保持旧行为）
                        standard_name = v_name
                        media_info: Optional[Dict[str, Any]] = None
                        group_cid: Optional[str] = None
                        if library_cid:
                            try:
                                info = await library_service.identify_file(self.client, v_name)
                            except Exception:
                                logger.exception(f"识别失败（回退未分类）: {v_name}")
                                info = None
                            org = await self._organize_into_library(v_fid, v_name, info, library_cid)
                            standard_name = org.get("standard_name") or v_name
                            media_info = org.get("info")
                            group_cid = org.get("group_cid")
                            ShareLinkModel.update(cur_id, file_name=standard_name)
                            logger.info(f"整理完成: {v_name} -> {standard_name}")

                        # 取 pickcode（move/rename 不改变 fid；pickcode 是文件属性，与分享无关）
                        pickcode = None
                        file_info = self.client.get_file_info(v_fid)
                        if file_info.get("state"):
                            data_list = file_info.get("data", [])
                            if isinstance(data_list, list) and data_list:
                                pickcode = data_list[0].get("pick_code")
                                if pickcode:
                                    ShareLinkModel.update(cur_id, saved_pickcode=pickcode)

                        items.append({
                            "cur_id": cur_id, "fid": v_fid, "name": standard_name,
                            "pickcode": pickcode, "media_info": media_info,
                            "group_cid": group_cid,
                        })
                    except Exception:
                        logger.exception(f"处理转存文件失败: {v}")
                    if vi < len(videos) - 1:
                        await asyncio.sleep(SHARE_LINK_INTERVAL)

                if not items:
                    fail_count += 1
                    continue

                folder_mode = bool(share_as_folder and library_cid)

                # ---- 阶段二：分享 ----
                if folder_mode:
                    link_ok = await self._share_groups(items, library_cid)
                else:
                    link_ok = 0
                    for it in items:
                        if self._share_one(it):
                            link_ok += 1
                        await asyncio.sleep(SHARE_LINK_INTERVAL)

                if link_ok > 0:
                    success_count += 1
                else:
                    fail_count += 1

                # 清理 A 目录残留：转存产生的子文件夹（视频已移到 B，剩空壳/字幕残留）
                if self._cleanup_after_share():
                    after_ids = self._top_ids(search_cid)
                    leftovers = [nid for nid in set(after_ids) - set(before_ids)
                                 if ("cid" in after_ids[nid] and "fid" not in after_ids[nid])]
                    if leftovers:
                        logger.info(f"清理 A 残留目录: {leftovers}")
                        self.client.delete_files(leftovers)

            except Exception as e:
                print(f"[ERROR] 处理链接异常: {str(e)}, link_info={link_info}")
                fail_count += 1
                continue
            # 防风控：每条处理完间隔一下，避免短时间密集生成分享触发风控
            if idx < total - 1:
                await asyncio.sleep(SHARE_LINK_INTERVAL)

        TaskModel.update(
            task_id,
            status="completed",
            progress=total,
            message=f"成功: {success_count}, 跳过: {skip_count}, 失败: {fail_count}",
            result=json.dumps({"success": success_count, "skipped": skip_count, "failed": fail_count})
        )

    def _make_share_link(self, share_ids: List[str]) -> Optional[tuple]:
        """创建永久分享 + 随机访问码 + 自动填充。成功返回 (share_code, receive_code, link)。"""
        share_result = self.client.create_share(share_ids, share_duration=-1)
        if not share_result.get("state"):
            logger.error(f"创建分享失败: {share_result}")
            return None
        sc = (share_result.get("data") or {}).get("share_code")
        if not sc:
            return None
        pwd = SHARE_PASSWORD or "".join(
            random.choices(string.ascii_lowercase + string.digits, k=4))
        upd = self.client.update_share(sc, receive_code=pwd,
                                       share_duration=-1, auto_fill_recvcode=1)
        rc = pwd if upd.get("state") else None
        link = f"https://115.com/s/{sc}"
        if rc:
            link = f"{link}?password={rc}"
        return sc, rc, link

    def _share_one(self, it: Dict[str, Any]) -> bool:
        """逐文件分享（旧行为 / 降级容错用）。返回是否成功进入分享流程。"""
        made = self._make_share_link([it["fid"]])
        if not made:
            ShareLinkModel.update(it["cur_id"], status="failed")
            return False
        sc, rc, link = made
        ShareLinkModel.update(it["cur_id"], status="shared", my_share_code=sc,
                              my_share_link=link, my_receive_code=rc)
        audit = self._check_audit_status(sc)
        ShareLinkModel.update(it["cur_id"], audit_status=audit)
        if audit == "failed":
            logger.warning(f"分享审核未通过，自动取消: {sc}")
            self.client.cancel_share(sc)
            ShareLinkModel.update(it["cur_id"], status="canceled",
                                  notes="审核未通过，已自动取消分享")
            return False
        if audit == "passed" and it["pickcode"]:
            self._generate_strm(it["cur_id"], it["pickcode"], it["name"], it["media_info"])
        if audit != "failed":
            # 审核通过即完成；删源是可选项（默认关，删源会导致播放重存撞 4200045）
            ShareLinkModel.update(it["cur_id"], status="completed")
            if self._cleanup_after_share():
                if self.client.delete_files([it["fid"]]).get("state"):
                    logger.info(f"已删源文件: {it['name']}")
        return True

    def _probe_audit(self, fid: str) -> str:
        """预审探测：单文件 create_share → 查审核 → cancel（仅探测不保留）。

        115 无「未分享先查违规」的 API，只能用 create_share 触发审核。
        返回 passed/failed/unknown/pending；failed 表示确定违规，应剔除。
        """
        sr = self.client.create_share([fid], share_duration=-1)
        if not sr.get("state"):
            return "unknown"
        sc = (sr.get("data") or {}).get("share_code")
        if not sc:
            return "unknown"
        try:
            return self._check_audit_status(sc)
        finally:
            try:
                self.client.cancel_share(sc)
            except Exception:
                logger.exception("取消探测分享失败: %s", sc)

    async def _share_groups(self, items: List[Dict[str, Any]], library_cid: str) -> int:
        """按作品目录分组整目录分享：预审剔除违规集 → 干净目录一次分享 → 审核 → STRM → 删源。

        同一作品目录（group_cid）的多集共用同一个 my_share_code，只产生一条 115 分享。
        目录分享审核 failed（预审漏判）时降级为逐文件分享，保证不整挂。
        返回成功进入分享流程的集数。
        """
        groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        solo: List[Dict[str, Any]] = []
        for it in items:
            if it.get("group_cid"):
                groups[it["group_cid"]].append(it)
            else:
                solo.append(it)

        ok = 0
        vio_cid: Optional[str] = None
        for gcid, members in groups.items():
            kept: List[Dict[str, Any]] = []
            for it in members:
                st = self._probe_audit(it["fid"])
                if st == "failed":
                    logger.warning(f"预审探测违规，剔除: {it['name']}")
                    if vio_cid is None:
                        vio_cid = self._ensure_dir(self.client, library_cid, "违规剔除")
                    if vio_cid:
                        try:
                            self.client.move_file(vio_cid, [it["fid"]])
                        except Exception:
                            logger.exception("移动违规文件失败: %s", it["name"])
                    ShareLinkModel.update(
                        it["cur_id"], audit_status="failed", status="canceled",
                        notes="预审探测违规，已剔除到 违规剔除 目录")
                else:
                    kept.append(it)
                await asyncio.sleep(SHARE_LINK_INTERVAL)
            if not kept:
                continue

            made = self._make_share_link([gcid])
            if not made:
                for it in kept:
                    if self._share_one(it):
                        ok += 1
                    await asyncio.sleep(SHARE_LINK_INTERVAL)
                continue
            sc, rc, link = made
            audit = self._check_audit_status(sc)
            if audit == "failed":
                # 预审漏判：取消目录分享，降级逐文件
                logger.warning(f"目录分享审核未通过，取消并降级逐文件: {sc}")
                self.client.cancel_share(sc)
                for it in kept:
                    if self._share_one(it):
                        ok += 1
                    await asyncio.sleep(SHARE_LINK_INTERVAL)
                continue

            for it in kept:
                ShareLinkModel.update(
                    it["cur_id"], status="shared", my_share_code=sc,
                    my_share_link=link, my_receive_code=rc, audit_status=audit)
                if audit == "passed" and it["pickcode"]:
                    self._generate_strm(it["cur_id"], it["pickcode"],
                                        it["name"], it["media_info"])
                if audit != "failed":
                    # 审核未失败即完成；删源是可选项（默认关，删源会导致播放重存撞 4200045）
                    ShareLinkModel.update(it["cur_id"], status="completed")
                    if self._cleanup_after_share():
                        if self.client.delete_files([it["fid"]]).get("state"):
                            logger.info(f"已删源文件: {it['name']}")
                ok += 1
                await asyncio.sleep(0.3)

        for it in solo:
            if self._share_one(it):
                ok += 1
            await asyncio.sleep(SHARE_LINK_INTERVAL)
        return ok

    def _check_audit_status(self, share_code: str) -> str:
        """检查分享审核状态"""
        try:
            result = self.client.check_share_audit(share_code)
            if result.get("state"):
                data = result.get("data", {})
                # 115 API返回share_state字段：8=审核中，其他值可能表示通过或失败
                share_state = data.get("share_state")
                audit_status_field = data.get("audit_status")
                
                # 优先使用audit_status字段，如果不存在则使用share_state
                if audit_status_field is not None:
                    if audit_status_field == 1:
                        return "passed"
                    elif audit_status_field == 2:
                        return "failed"
                    else:
                        return "pending"
                elif share_state is not None:
                    # share_state: 8通常表示审核中
                    if share_state == 8:
                        return "pending"
                    else:
                        return "passed"
                else:
                    return "pending"
            return "unknown"
        except Exception:
            return "unknown"
    
    def _generate_strm(self, link_id: int, pickcode: str, file_name: str,
                       media_info: Optional[Dict[str, Any]] = None):
        """生成STRM文件。

        模式由 settings.strm_mode 控制：
          - redirect（默认）: 内容为本服务 302 播放地址，直链过期也能播，
            外部播放器（VLC/Infuse/Emby）可直接打开该 STRM 播放
          - direct: 把当次取到的直链写死（链接会过期，仅调试用）

        :param media_info: 可选，刮削识别结果（title/category/year/season/episode），
                           传入则媒体库用 TMDB 中文名入库，比正则更准
        """
        try:
            stem = Path(file_name).stem
            strm_file_name = f"{stem}.strm"
            strm_path = STRM_DIR / strm_file_name
            mode = (SettingsModel.get("strm_mode") or "").strip() or "redirect"

            if mode == "redirect":
                content = f"{self._external_base()}/play/{link_id}/{quote(file_name)}"
            else:
                client = self._client_or_none()
                if not client:
                    logger.warning("生成STRM跳过：115 未登录 link_id=%s", link_id)
                    return
                play = client.get_video_stream_url(pickcode)
                if not play.get("url"):
                    return
                content = play["url"]

            strm_path.write_text(content, encoding="utf-8")
            ShareLinkModel.update(link_id, strm_path=str(strm_path))
            # STRM 就绪后自动入媒体库（有刮削信息用刮削名，否则正则快扫）
            self._add_to_library(link_id, file_name, str(strm_path), media_info)
            # 同步上传到 115 自定义目录（失败不阻塞，仅记日志）
            self._upload_strm_to_115(str(strm_path), file_name, media_info)
        except Exception:
            logger.exception("生成STRM失败: link_id=%s", link_id)

    def _upload_strm_to_115(self, local_strm_path: str, file_name: str,
                            media_info: Optional[Dict[str, Any]],
                            remote_name: Optional[str] = None):
        """把本地 STRM 同步上传到 115 自定义目录（按作品树组织）。

        settings.strm_upload_enabled=1 且 strm_upload_cid 有值时执行。
        失败仅记日志，不影响主流程（本地 STRM + WebDAV 仍可用）。

        铁律：**先上传成功，再删同名旧文件**。115 上传接口在突发连发时会返回
        401（initupload.php 限流），若先删后传，失败一次就永久丢一个 STRM。

        :param remote_name: 115 上的目标文件名（含 .strm）。不给则由 file_name 推导。
        """
        try:
            if (SettingsModel.get("strm_upload_enabled") or "").strip() != "1":
                return
            root = (SettingsModel.get("strm_upload_cid") or "").strip()
            if not root:
                return
            client = self._client_or_none()
            if not client:
                logger.warning("STRM 上传：115 未登录，跳过 %s", file_name)
                return
            if media_info and media_info.get("title"):
                category = media_info.get("category") or "movie"
                top = "电影" if category == "movie" else "剧集"
                cur = self._ensure_dir(client, root, top)
                cur = self._ensure_dir(client, cur,
                                       library_service._work_folder_name(media_info)) if cur else None
                if cur and category == "tv":
                    season = int(media_info.get("season") or 1)
                    cur = self._ensure_dir(client, cur, f"Season {season:02d}")
                target_cid = cur
            else:
                target_cid = self._ensure_dir(client, root, "未分类")
            if not target_cid:
                logger.warning("STRM 上传：目标目录创建失败，跳过")
                return
            strm_name = remote_name or (Path(file_name).stem + ".strm")

            # 上传前先记下同名旧文件 fid（重跑整理/重复入库时 115 会存成
            # "名(1).strm"，媒体库里会出现两份）
            old_fids = self._find_same_name_fids(client, target_cid, strm_name)

            resp = self._upload_with_retry(client, local_strm_path, target_cid, strm_name)
            if not resp:
                logger.warning("STRM 上传 115 失败（已重试 %d 次）: %s",
                               STRM_UPLOAD_RETRIES, strm_name)
                return
            # 上传成功后才清理同名旧文件
            new_fid = str((resp.get("data") or {}).get("file_id") or "") \
                if isinstance(resp, dict) else ""
            try:
                for fid in old_fids:
                    # 关键：排除本次刚上传的新文件，否则新旧一起删
                    # （这正是 115 上「Season 01」目录变空的根因）
                    if new_fid and fid == new_fid:
                        continue
                    client.delete_files([fid])
                    logger.info("STRM 上传：删除同名旧文件 %s", fid)
            except Exception:
                logger.exception("STRM 上传：清理同名旧文件失败")
        except Exception:
            logger.exception("STRM 上传 115 异常")

    @staticmethod
    def _find_same_name_fids(client: P115Client, target_cid: str,
                             strm_name: str) -> List[str]:
        """列目录找与 strm_name 同名的旧文件 fid（115 重名会自动加 " (1)" 后缀）。"""
        fids: List[str] = []
        try:
            for it in client.list_all_files(target_cid):
                if "cid" in it and "fid" not in it:
                    continue
                nm = it.get("n") or it.get("name") or ""
                if nm == strm_name or nm.startswith(strm_name[:-5] + "("):
                    fid = str(it.get("fid") or "")
                    if fid:
                        fids.append(fid)
        except Exception:
            logger.exception("列出目录找同名旧文件失败: %s", target_cid)
        return fids

    @staticmethod
    def _upload_with_retry(client: P115Client, local_path: str, target_cid: str,
                           filename: str) -> Optional[Dict[str, Any]]:
        """上传单个文件到 115，失败按退避重试。

        115 的 initupload.php 在连发时返回 401（限流），间隔几秒即可恢复。
        返回成功响应（state=True），失败返回 None。
        """
        last = None
        for attempt in range(STRM_UPLOAD_RETRIES):
            try:
                resp = client.upload_file(local_path, target_cid, filename=filename)
                last = resp
                if _upload_ok(resp):
                    return resp
                logger.warning("STRM 上传返回失败(第%d次): %s",
                               attempt + 1, str(resp)[:200])
            except Exception as e:
                last = {"error": f"{type(e).__name__}: {e}"}
                logger.warning("STRM 上传异常(第%d次) %s: %s",
                               attempt + 1, filename, type(e).__name__)
                if "401" in str(e):
                    # 401 多为 user_key 被服务端临时拒绝，清缓存让下次重取
                    p115_client.clear_user_key_cache()
            if attempt < STRM_UPLOAD_RETRIES - 1:
                time.sleep(STRM_UPLOAD_RETRY_DELAY * (attempt + 1))
        logger.warning("STRM 上传最终失败 %s: %s", filename, str(last)[:300])
        return None

    @staticmethod
    def _external_base() -> str:
        """外部访问基础地址：优先 settings.external_base_url，否则自动探测本机局域网 IP。"""
        configured = (SettingsModel.get("external_base_url") or "").strip().rstrip("/")
        if configured:
            return configured
        ip = "127.0.0.1"
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
        except OSError:
            pass
        return f"http://{ip}:{APP_PORT}"

    @staticmethod
    def _ensure_dir(client, parent_cid: str, name: str) -> Optional[str]:
        """在 parent_cid 下取或创建名为 name 的子目录，返回其 cid。失败返回 None。

        顺序：**先列出找同名 → 没有才创建 → 再列出找同名**。
        直接 create 会让并发场景（多个 STRM 同时请求同一季目录）各建一份，
        媒体库里出现两个同名「Season 01」目录。
        """
        safe = library_service._safe_name(name)
        with _ensure_dir_lock:
            found = _find_dir(client, parent_cid, safe)
            if found:
                return found
            try:
                r = client.create_directory(safe, parent_cid=parent_cid)
            except Exception:
                logger.exception("创建目录失败: %s", name)
                return None
            cid = (r or {}).get("cid") or (r or {}).get("file_id")
            if not cid and isinstance((r or {}).get("data"), dict):
                cid = r["data"].get("cid")
            if cid:
                return str(cid)
            # 创建失败可能是同名目录已存在：再列一次父目录找同名目录
            found = _find_dir(client, parent_cid, safe)
            if found:
                return found
        logger.warning("目录创建失败且未找到同名目录: %s", name)
        return None

    def _client_or_none(self) -> Optional[P115Client]:
        """拿一个可用的 115 客户端；守护进程里 self.client 可能是 None。

        init_client() 只在启动事件里调过一次，若当时 cookies 为空则单例的
        client 一直是 None，后续所有 STRM 上传都会 AttributeError。
        """
        if self.client is not None:
            return self.client
        try:
            cookies = P115Client.load_cookies()
            if cookies:
                self.client = P115Client(cookies)
                logger.info("115 客户端未初始化，已用本地 cookies 重建")
                return self.client
        except Exception:
            logger.exception("重建 115 客户端失败")
        return None

    # ---------- STRM 自动巡检（本地 ↔ 115 媒体库） ----------

    @staticmethod
    def _remote_strm_paths(client: P115Client, root: str) -> Dict[str, str]:
        """扫 115 媒体库目录树，返回 {相对路径: fid}（只收 .strm 文件）。

        相对路径形如 `剧集/狂飙 (2023) {tmdb-210757}/Season 01/狂飙 S01E01.strm`，
        与 sync_strm_to_115 算出的期望路径格式一致，可直接比对。
        """
        out: Dict[str, str] = {}

        def walk(cid: str, prefix: str):
            try:
                items = client.list_all_files(cid)
            except Exception:
                logger.exception("巡检列目录失败: %s", cid)
                return
            for it in items:
                name = it.get("n") or it.get("name") or ""
                if not name:
                    continue
                rel = f"{prefix}/{name}" if prefix else name
                if "cid" in it and "fid" not in it:
                    walk(str(it.get("cid")), rel)
                elif name.lower().endswith(".strm"):
                    out[rel] = str(it.get("fid") or "")

        walk(str(root), "")
        return out

    @staticmethod
    def _row_media_info(row: Dict[str, Any], quality: str = "") -> Optional[Dict[str, Any]]:
        """从 media_items 行还原渲染模板需要的 info。"""
        name = (row.get("name") or "").strip()
        if not name:
            return None
        category = row.get("category") or "movie"
        return {
            "title": name,
            "year": row.get("year"),
            "category": category,
            "season": row.get("season"),
            "episode": row.get("episode"),
            "tmdb_id": row.get("tmdb_id"),
            "quality": quality or "",
        }

    def _local_strm_for_row(self, row: Dict[str, Any]) -> Optional[Path]:
        """定位该媒体行对应的本地 STRM 文件（strm_path 优先，其次按名字找）。"""
        sp = (row.get("strm_path") or "").strip()
        if sp:
            p = Path(sp)
            if p.exists():
                return p
        sn = (row.get("strm_name") or "").strip()
        if sn:
            p = STRM_DIR / sn
            if p.exists():
                return p
        return None

    def sync_strm_to_115(self) -> Dict[str, Any]:
        """巡检：本地 STRM 与 115 媒体库比对，缺失的自动补传。

        补传前按当前命名模板把本地文件重命名成规范名
        （`狂飙 (Unknown) S01E01.strm` → `狂飙 S01E01.strm`、
        `奥本海默 Oppenheimer (2023)【…】.strm` → `奥本海默 (2023)【…】.strm`），
        并同步更新 share_links / media_items 里的路径。

        返回统计字典，供接口/前端展示。
        """
        result = {"checked": 0, "uploaded": 0, "renamed": 0, "skipped": 0,
                  "failed": 0, "errors": [], "details": []}
        if not _strm_sync_lock.acquire(blocking=False):
            result["errors"].append("已有巡检在进行中")
            return result
        try:
            return self._sync_strm_to_115_locked(result)
        finally:
            _strm_sync_lock.release()

    def _sync_strm_to_115_locked(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """sync_strm_to_115 的实际逻辑（已持有 _strm_sync_lock）。"""
        if (SettingsModel.get("strm_upload_enabled") or "").strip() != "1":
            result["errors"].append("未开启「同步 STRM 到 115」")
            return result
        root = (SettingsModel.get("strm_upload_cid") or "").strip()
        if not root:
            result["errors"].append("未配置 115 媒体库目录 cid")
            return result
        client = self._client_or_none()
        if not client:
            result["errors"].append("115 未登录")
            return result

        remote = self._remote_strm_paths(client, root)
        logger.info("STRM 巡检：115 媒体库现有 %d 个 strm", len(remote))

        rows = MediaModel.list_all(limit=20000)
        handled: set = set()   # 已处理过的本地文件（同一文件可能有多条媒体行）
        for row in rows:
            local = self._local_strm_for_row(row)
            if not local:
                result["skipped"] += 1
                continue
            key = str(local)
            if key in handled:
                continue
            handled.add(key)
            result["checked"] += 1

            # 画质标签从现有本地文件名里提取（模板要它）
            quality = library_service._extract_quality(local.stem)
            info = self._row_media_info(row, quality)
            if not info:
                result["skipped"] += 1
                continue

            # 期望的 115 侧路径与文件名
            if info["category"] == "tv":
                std_name = library_service._episode_file_name(info, local.suffix.lstrip(".") or "strm")
            else:
                std_name = library_service._movie_file_name(info, local.suffix.lstrip(".") or "strm")
            top = "电影" if info["category"] == "movie" else "剧集"
            rel_parts = [top, library_service._work_folder_name(info)]
            if info["category"] == "tv":
                rel_parts.append(f"Season {int(info.get('season') or 1):02d}")
            rel_parts.append(std_name)
            rel = "/".join(rel_parts)

            # 本地重命名成规范名（内容不变：STRM 里写的是 /play/{link_id}/原文件名）
            if local.name != std_name:
                old_path = str(local)
                target = local.parent / std_name
                try:
                    if target.exists() and target != local:
                        target.unlink()
                    local.rename(target)
                    local = target
                    result["renamed"] += 1
                    self._sync_local_paths(row, old_path, str(local))
                except Exception:
                    logger.exception("STRM 重命名失败: %s", local.name)
                    result["failed"] += 1
                    continue

            if rel in remote:
                result["skipped"] += 1
                continue

            # 缺失 → 补传（先传成功，再删同名旧文件）
            self._upload_strm_to_115(str(local), local.name, info, remote_name=std_name)
            # 传完再确认一次：失败时 remote 不含该路径
            remote = self._remote_strm_paths(client, root)
            if rel in remote:
                result["uploaded"] += 1
                result["details"].append({"ok": True, "path": rel})
                logger.info("STRM 巡检补传成功: %s", rel)
            else:
                result["failed"] += 1
                result["details"].append({"ok": False, "path": rel})
                logger.warning("STRM 巡检补传失败: %s", rel)

        logger.info("STRM 巡检完成：检查 %d，上传 %d，重命名 %d，跳过 %d，失败 %d",
                    result["checked"], result["uploaded"], result["renamed"],
                    result["skipped"], result["failed"])
        return result

    @staticmethod
    def _sync_local_paths(row: Dict[str, Any], old_path: str, new_path: str):
        """重命名后把新路径写回 media_items 和 share_links。

        :param old_path: 旧路径（用来兜底找 share_links 行：有的行 strm_path 为空）
        """
        try:
            MediaModel.update(int(row["id"]), strm_path=new_path,
                              strm_name=Path(new_path).name)
        except Exception:
            logger.exception("更新 media_items 路径失败: %s", new_path)
        lid = row.get("source_link_id")
        if not lid:
            # 有些 share_links 行没记 source_link_id，用旧路径反查
            try:
                from database import get_db
                with get_db() as conn:
                    r = conn.execute("SELECT id FROM share_links WHERE strm_path=? "
                                     "ORDER BY id DESC LIMIT 1", (old_path,)).fetchone()
                lid = r[0] if r else None
            except Exception:
                logger.exception("按旧路径反查 share_links 失败: %s", old_path)
        if lid:
            try:
                ShareLinkModel.update(int(lid), strm_path=new_path)
            except Exception:
                logger.exception("更新 share_links 路径失败: %s", new_path)

    async def monitor_strm_sync(self):
        """STRM 自动巡检：周期比对本地 STRM 与 115 媒体库，缺失的补传。

        之前只有「生成 STRM 时顺手传一次」，漏传/被删/改名的就再也补不回来
        （历史上 115 上「Season 01」目录变空就是这么丢的）。
        """
        await asyncio.sleep(STRM_SYNC_START_DELAY)
        while self.running:
            try:
                if (SettingsModel.get("strm_upload_enabled") or "").strip() == "1":
                    await asyncio.to_thread(self.sync_strm_to_115)
            except Exception:
                logger.exception("STRM 自动巡检异常")
            # 分片 sleep，让 stop_monitoring 能更快生效
            for _ in range(max(1, STRM_SYNC_INTERVAL // 5)):
                if not self.running:
                    return
                await asyncio.sleep(5)

    async def _organize_into_library(self, saved_file_id: str, original_name: str,
                                     info: Optional[Dict[str, Any]],
                                     library_cid: str) -> Dict[str, Any]:
        """把转存后的文件按刮削结果整理到目录 B。

        分类结构：
          电影: B/电影/{title} ({year})/{standard_name}
          剧集: B/剧集/{title} ({year})/Season {NN}/{standard_name}
          识别失败: B/未分类/{原名}
        move/rename 不改变文件 fid，后续取 pickcode/分享/删除仍按原 fid 操作。
        返回 {standard_name, info, file_cid, group_cid}：
          - file_cid: 文件最终所在目录 cid
          - group_cid: 作品根目录 cid（整目录分享目标）；未分类为 None
        """
        ext = original_name.rsplit(".", 1)[-1].lower() if "." in original_name else "mp4"
        file_cid: Optional[str] = None
        group_cid: Optional[str] = None
        if info and info.get("title"):
            category = info.get("category") or "movie"
            top = "电影" if category == "movie" else "剧集"
            cur = self._ensure_dir(self.client, library_cid, top)
            if not cur:
                logger.error(f"建分类目录失败: {top}")
                return {"standard_name": original_name, "info": info,
                        "file_cid": None, "group_cid": None}
            await asyncio.sleep(0.3)
            cur = self._ensure_dir(self.client, cur, library_service._work_folder_name(info))
            if not cur:
                logger.error(f"建作品目录失败: {library_service._work_folder_name(info)}")
                return {"standard_name": original_name, "info": info,
                        "file_cid": None, "group_cid": None}
            group_cid = cur  # 作品根目录（电影=最终目录，剧集=Season 父目录）
            await asyncio.sleep(0.3)
            if category == "tv":
                season = int(info.get("season") or 1)
                cur = self._ensure_dir(self.client, cur, f"Season {season:02d}")
                if not cur:
                    logger.error(f"建季目录失败: Season {season:02d}")
                    return {"standard_name": original_name, "info": info,
                            "file_cid": group_cid, "group_cid": group_cid}
                await asyncio.sleep(0.3)
                standard_name = library_service._episode_file_name(info, ext)
            else:
                standard_name = library_service._movie_file_name(info, ext)
            file_cid = cur
        else:
            file_cid = self._ensure_dir(self.client, library_cid, "未分类")
            if not file_cid:
                logger.error("建未分类目录失败")
            await asyncio.sleep(0.3)
            standard_name = original_name

        try:
            self.client.move_file(file_cid, [saved_file_id])
            await asyncio.sleep(0.5)
            if standard_name != original_name:
                self.client.rename_file(saved_file_id, standard_name)
                await asyncio.sleep(0.5)
        except Exception:
            logger.exception(f"整理移动失败: {original_name}")
        return {"standard_name": standard_name, "info": info,
                "file_cid": file_cid, "group_cid": group_cid}

    @staticmethod
    def _add_to_library(link_id: int, file_name: str, strm_path: str,
                        media_info: Optional[Dict[str, Any]] = None):
        """入库媒体库。有刮削信息（含 TMDB 中文名）则用之，否则正则快扫。"""
        try:
            if media_info and media_info.get("title"):
                info = media_info
                source = "tmdb" if media_info.get("tmdb_id") else "regex"
            else:
                info = regex_parse(file_name)
                source = "regex"
            # 正则识别不出标题（文件名只有集号/纯年份）→ 用原始文件名兜底，避免入库空标题
            name = (info.get("title") or "").strip() or file_name.rsplit(".", 1)[0].strip() or file_name
            strm_name = Path(strm_path).name
            MediaModel.upsert(
                name=name,
                category=info["category"],
                year=info.get("year"),
                season=info.get("season"),
                episode=info.get("episode"),
                source_link_id=link_id,
                source_name=file_name,
                strm_path=strm_path,
                strm_name=strm_name,
                identify_source=source,
                poster_url=info.get("poster_url") or None,
                overview=info.get("overview") or None,
                rating=info.get("rating") or None,
                tmdb_id=info.get("tmdb_id") or None,
            )
        except Exception:
            logger.exception("媒体库入库失败: link_id=%s", link_id)

    @staticmethod
    def _item_id(item: Dict[str, Any]) -> str:
        return str(item.get("cid") or item.get("fid") or item.get("id"))

    def _top_ids(self, cid: str) -> Dict[str, Dict[str, Any]]:
        """某目录顶层条目，按 id 索引。用于转存前后 diff。"""
        out = {}
        try:
            for it in self.client.list_all_files(cid=cid):
                out[self._item_id(it)] = it
        except Exception:
            logger.exception(f"列目录失败: {cid}")
        return out

    def _resolve_saved_videos(self, target_cid: str,
                               before: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        """转存后定位新增的视频文件：顶层 diff；新增目录则递归扫描。

        115 转存结果不固定：单文件分享可能直接落在目标目录顶层，
        也可能被还原成一个子文件夹（内含视频+字幕），且真实文件名常与
        snap 返回的 n 不同。所以不能按 name+size 反查，改用目录 diff + 递归扫。
        返回 [{fid, name, size, sha}]，非视频（字幕等）忽略。
        """
        after = self._top_ids(target_cid)
        new_ids = set(after) - set(before)
        found: List[Dict[str, Any]] = []
        for nid in new_ids:
            it = after[nid]
            is_dir = "cid" in it and "fid" not in it
            if is_dir:
                # 新增目录：递归扫视频（复用 library_service.scan_videos）
                for v in library_service.scan_videos(self.client, self._item_id(it)):
                    found.append(v)
            else:
                name = it.get("n") or it.get("name") or ""
                if library_service._is_video(name):
                    found.append({
                        "name": name,
                        "fid": str(it.get("fid")),
                        "size": it.get("s", 0),
                        "sha": (it.get("sha") or "").upper(),
                    })
        return found

    async def monitor_audit_status(self):
        """监控审核状态"""
        while self.running:
            try:
                pending_links = ShareLinkModel.get_pending_audit()

                # 整目录分享时多集共用同一个 my_share_code，去重只审核一次；
                # 一次审核结果批量作用到该码下所有行。
                seen_codes: set = set()
                for link in pending_links:
                    my_share_code = link.get("my_share_code")
                    if not my_share_code or my_share_code in seen_codes:
                        continue
                    seen_codes.add(my_share_code)

                    audit_status = self._check_audit_status(my_share_code)
                    group_rows = ShareLinkModel.get_by_my_share_code(my_share_code)

                    if audit_status == "passed":
                        for row in group_rows:
                            pickcode = row.get("saved_pickcode")
                            if pickcode and not row.get("strm_path"):
                                # 主流程未即时生成 STRM（审核当时 pending），这里补生成。
                                # 必须重新识别拿 media_info，否则 _add_to_library 会 fallback
                                # 到 regex_parse(标准名)，把 "(Year)" 吞进 title 导致 name 错乱。
                                fname = row.get("file_name") or "unknown"
                                media_info = None
                                try:
                                    media_info = await library_service.identify_file(self.client, fname)
                                except Exception:
                                    logger.exception(f"补识别失败: {fname}")
                                self._generate_strm(row["id"], pickcode, fname, media_info)

                            saved_file_id = row.get("saved_file_id")
                            if row.get("status") != "completed":
                                ShareLinkModel.update(row["id"], status="completed")
                            if saved_file_id and self._cleanup_after_share():
                                self.client.delete_files([saved_file_id])
                            ShareLinkModel.update(row["id"], audit_status=audit_status)

                    elif audit_status == "failed":
                        # 审核未通过 → 自动取消分享，避免账号风险
                        logger.warning(f"监控发现分享审核未通过，自动取消分享: {my_share_code}")
                        self.client.cancel_share(my_share_code)
                        for row in group_rows:
                            saved_file_id = row.get("saved_file_id")
                            if saved_file_id and self._cleanup_after_share():
                                self.client.delete_files([saved_file_id])
                            ShareLinkModel.update(
                                row["id"], audit_status="failed", status="canceled",
                                notes="审核未通过，已自动取消分享")
                    else:
                        for row in group_rows:
                            ShareLinkModel.update(row["id"], audit_status=audit_status)

                await asyncio.sleep(AUDIT_CHECK_INTERVAL)
            except Exception:
                await asyncio.sleep(AUDIT_CHECK_INTERVAL)
    
    def start_monitoring(self):
        """启动监控"""
        self.running = True
        asyncio.create_task(self.monitor_audit_status())
        asyncio.create_task(self.monitor_violations())
        asyncio.create_task(self.monitor_strm_sync())

    def stop_monitoring(self):
        """停止监控"""
        self.running = False

    async def monitor_violations(self):
        """违规分享自动监控：周期扫全量历史分享，违规的自动取消。

        和 monitor_audit_status 分开跑：那个只查 share_links 表里登记过的分享码，
        覆盖不到「整理分享」模块直接生成的分享；这个走 list_all_my_shares 全量扫。
        """
        import cleanup_service
        # 启动后先等一会，避免和启动期的其它 115 请求撞一起
        await asyncio.sleep(20)
        while self.running:
            try:
                cfg = cleanup_service.monitor_config()
                if cfg["enabled"] and self.client:
                    cleanup_service._monitor_state["running"] = True
                    await cleanup_service.run_violation_scan(self.client)
            except Exception:
                logger.exception("违规自动监控异常")
            finally:
                cleanup_service._monitor_state["running"] = False
            # 间隔可能运行时被改，重新读
            try:
                wait = cleanup_service.monitor_config()["interval"]
            except Exception:
                wait = cleanup_service.DEFAULT_INTERVAL
            # 分片 sleep，让 stop_monitoring 能更快生效
            for _ in range(max(1, wait // 5)):
                if not self.running:
                    return
                await asyncio.sleep(5)


# 全局任务服务实例
task_service = TaskService()
