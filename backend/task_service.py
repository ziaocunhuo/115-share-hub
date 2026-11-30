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
from collections import defaultdict
from typing import Optional, Dict, Any, List
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from config import STRM_DIR, AUDIT_CHECK_INTERVAL, CLEANUP_AFTER_SHARE, SHARE_PASSWORD, APP_PORT
from database import ShareLinkModel, TaskModel, SettingsModel, MediaModel, file_fingerprint
from p115_client import P115Client
from ai_service import regex_parse
import library_service

# 防风控：每条链接处理（转存+分享）之间的间隔（秒），「一点点生成分享」
SHARE_LINK_INTERVAL = float(os.getenv("SHARE_LINK_INTERVAL", "3"))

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
            mode = SettingsModel.get("strm_mode", "redirect")

            if mode == "redirect":
                content = f"{self._external_base()}/play/{link_id}/{quote(file_name)}"
            else:
                play = self.client.get_video_stream_url(pickcode)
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
                            media_info: Optional[Dict[str, Any]]):
        """把本地 STRM 同步上传到 115 自定义目录（按作品树组织）。

        settings.strm_upload_enabled=1 且 strm_upload_cid 有值时执行。
        失败仅记日志，不影响主流程（本地 STRM + WebDAV 仍可用）。
        """
        try:
            if (SettingsModel.get("strm_upload_enabled") or "").strip() != "1":
                return
            root = (SettingsModel.get("strm_upload_cid") or "").strip()
            if not root:
                return
            if media_info and media_info.get("title"):
                category = media_info.get("category") or "movie"
                top = "电影" if category == "movie" else "剧集"
                cur = self._ensure_dir(self.client, root, top)
                cur = self._ensure_dir(self.client, cur,
                                       library_service._work_folder_name(media_info)) if cur else None
                if cur and category == "tv":
                    season = int(media_info.get("season") or 1)
                    cur = self._ensure_dir(self.client, cur, f"Season {season:02d}")
                target_cid = cur
            else:
                target_cid = self._ensure_dir(self.client, root, "未分类")
            if not target_cid:
                logger.warning("STRM 上传：目标目录创建失败，跳过")
                return
            resp = self.client.upload_file(local_strm_path, target_cid,
                                            filename=Path(file_name).stem + ".strm")
            if not (isinstance(resp, dict) and resp.get("state")):
                logger.warning("STRM 上传 115 失败: %s", resp)
        except Exception:
            logger.exception("STRM 上传 115 异常")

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
        """在 parent_cid 下取或创建名为 name 的子目录，返回其 cid。失败返回 None。"""
        safe = library_service._safe_name(name)
        r = client.create_directory(safe, parent_cid=parent_cid)
        cid = (r or {}).get("cid") or (r or {}).get("file_id")
        if not cid and isinstance((r or {}).get("data"), dict):
            cid = r["data"].get("cid")
        if cid:
            return str(cid)
        # 创建失败可能是同名目录已存在：列出父目录找同名目录
        try:
            for it in client.list_all_files(parent_cid):
                if (it.get("n") or it.get("name")) == safe and "cid" in it and "fid" not in it:
                    return str(it.get("cid"))
        except Exception:
            logger.exception(f"查找已存在目录失败: {name}")
        return None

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
            strm_name = Path(strm_path).name
            MediaModel.upsert(
                name=info["title"],
                category=info["category"],
                year=info.get("year"),
                season=info.get("season"),
                episode=info.get("episode"),
                source_link_id=link_id,
                source_name=file_name,
                strm_path=strm_path,
                strm_name=strm_name,
                identify_source=source,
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
    
    def stop_monitoring(self):
        """停止监控"""
        self.running = False


# 全局任务服务实例
task_service = TaskService()
