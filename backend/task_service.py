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
from typing import Optional, Dict, Any, List
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from config import STRM_DIR, AUDIT_CHECK_INTERVAL, CLEANUP_AFTER_SHARE, SHARE_PASSWORD, APP_PORT
from database import ShareLinkModel, TaskModel, SettingsModel, MediaModel, file_fingerprint
from p115_client import P115Client
from ai_service import regex_parse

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
    
    async def process_share_links(self, task_id: int, links: List[Dict[str, str]], target_cid: Optional[str] = None):
        """处理分享链接：转存 -> 分享 -> 检查审核 -> 生成STRM -> 删除转存文件"""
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
                
                # 3. 转存文件 - 使用fid字段，支持指定目标目录
                file_ids = [str(f.get("fid")) for f in files]
                logger.info(f"Saving files with file_ids: {file_ids}, target_cid: {target_cid}")
                save_result = self.client.save_share_files(share_code, receive_code, file_ids, target_cid=target_cid or "0")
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
                
                # 获取转存后的文件ID - API返回recv_file_count但不返回file_ids
                # 需要通过list_files查找刚保存的文件
                time.sleep(1)  # 等待文件保存完成
                search_cid = target_cid or "0"
                list_result = self.client.list_files(cid=search_cid, offset=0, limit=100)
                logger.info(f"list_files response (cid={search_cid}): {list_result}")
                saved_file_id = None
                
                if list_result.get("state"):
                    saved_files = list_result.get("data", [])
                    # 查找匹配的文件（按文件名和大小）
                    for saved_file in saved_files:
                        if (saved_file.get("n") == file_name and 
                            saved_file.get("s") == file_size):
                            saved_file_id = str(saved_file.get("fid"))
                            break
                
                logger.info(f"Found saved_file_id: {saved_file_id}")
                
                if not saved_file_id:
                    logger.error(f"未找到转存的文件，file_name={file_name}, file_size={file_size}")
                    ShareLinkModel.update(link_id, status="failed")
                    fail_count += 1
                    continue
                
                ShareLinkModel.update(link_id, status="saved", saved_file_id=saved_file_id)
                
                # 4. 获取文件pickcode
                logger.info(f"Getting file info for file_id: {saved_file_id}")
                file_info = self.client.get_file_info(saved_file_id)
                logger.info(f"get_file_info response: {file_info}")
                pickcode = None
                if file_info.get("state"):
                    data_list = file_info.get("data", [])
                    if isinstance(data_list, list) and len(data_list) > 0:
                        pickcode = data_list[0].get("pick_code")
                    logger.info(f"Found pickcode: {pickcode}")
                    if pickcode:
                        ShareLinkModel.update(link_id, saved_pickcode=pickcode)
                else:
                    logger.error(f"获取文件信息失败: {file_info}")
                
                # 5. 创建自己的分享链接，然后设置为长期有效 + 访问密码 + 链接自动填充口令
                share_result = self.client.create_share([saved_file_id], share_duration=-1)

                if share_result.get("state"):
                    share_data = share_result.get("data", {})
                    my_share_code = share_data.get("share_code")
                    my_share_link = f"https://115.com/s/{my_share_code}"

                    # 设置为长期分享并生成访问密码（提取码）
                    share_pwd = SHARE_PASSWORD or "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
                    update_result = self.client.update_share(
                        my_share_code,
                        receive_code=share_pwd,
                        share_duration=-1,
                        auto_fill_recvcode=1
                    )
                    my_receive_code = share_pwd if update_result.get("state") else None
                    if my_receive_code:
                        # 分享链接带上提取码，打开时自动填充
                        my_share_link = f"{my_share_link}?password={my_receive_code}"
                    logger.info(f"update_share result: {update_result}")

                    ShareLinkModel.update(
                        link_id,
                        status="shared",
                        my_share_code=my_share_code,
                        my_share_link=my_share_link,
                        my_receive_code=my_receive_code
                    )

                    # 6. 检查审核状态
                    audit_status = self._check_audit_status(my_share_code)
                    ShareLinkModel.update(link_id, audit_status=audit_status)

                    # 7. 审核未通过 → 自动取消分享，避免账号风险
                    if audit_status == "failed":
                        logger.warning(f"分享审核未通过，自动取消分享: {my_share_code}")
                        cancel_result = self.client.cancel_share(my_share_code)
                        logger.info(f"cancel_share result: {cancel_result}")
                        ShareLinkModel.update(link_id, status="canceled", notes="审核未通过，已自动取消分享")
                    # 审核通过则生成STRM
                    elif audit_status == "passed" and pickcode:
                        self._generate_strm(link_id, pickcode, file_name)

                    # 8. 删除转存文件（分享成功后立即删除，释放空间）
                    if CLEANUP_AFTER_SHARE and audit_status != "failed":
                        logger.info(f"Deleting saved file: {saved_file_id}")
                        delete_result = self.client.delete_files([saved_file_id])
                        logger.info(f"delete_files response: {delete_result}")
                        if delete_result.get("state"):
                            ShareLinkModel.update(link_id, status="completed")
                        else:
                            logger.error(f"删除文件失败: {delete_result}")
                            ShareLinkModel.update(link_id, status="shared")

                    success_count += 1
                else:
                    logger.error(f"创建分享失败: {share_result}")
                    fail_count += 1
                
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
    
    def _generate_strm(self, link_id: int, pickcode: str, file_name: str):
        """生成STRM文件。

        模式由 settings.strm_mode 控制：
          - redirect（默认）: 内容为本服务 302 播放地址，直链过期也能播，
            外部播放器（VLC/Infuse/Emby）可直接打开该 STRM 播放
          - direct: 把当次取到的直链写死（链接会过期，仅调试用）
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
            # STRM 就绪后自动入媒体库（正则快扫，AI 识别可在媒体库页手动重跑）
            self._add_to_library(link_id, file_name, str(strm_path))
        except Exception:
            logger.exception("生成STRM失败: link_id=%s", link_id)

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
    def _add_to_library(link_id: int, file_name: str, strm_path: str):
        """按正则快扫入库媒体库（名称带季集信息的自动归到剧集）。"""
        try:
            info = regex_parse(file_name)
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
                identify_source="regex",
            )
        except Exception:
            logger.exception("媒体库入库失败: link_id=%s", link_id)
    
    async def monitor_audit_status(self):
        """监控审核状态"""
        while self.running:
            try:
                pending_links = ShareLinkModel.get_pending_audit()
                
                for link in pending_links:
                    my_share_code = link.get("my_share_code")
                    if not my_share_code:
                        continue

                    audit_status = self._check_audit_status(my_share_code)

                    if audit_status == "passed":
                        pickcode = link.get("saved_pickcode")
                        if pickcode and not link.get("strm_path"):
                            self._generate_strm(link["id"], pickcode, link.get("file_name", "unknown"))

                        saved_file_id = link.get("saved_file_id")
                        if saved_file_id and CLEANUP_AFTER_SHARE and link.get("status") != "completed":
                            self.client.delete_files([saved_file_id])
                            ShareLinkModel.update(link["id"], status="completed")

                        ShareLinkModel.update(link["id"], audit_status=audit_status)

                    elif audit_status == "failed":
                        # 审核未通过 → 自动取消分享，避免账号风险
                        logger.warning(f"监控发现分享审核未通过，自动取消分享: {my_share_code}")
                        cancel_result = self.client.cancel_share(my_share_code)
                        logger.info(f"cancel_share result: {cancel_result}")

                        saved_file_id = link.get("saved_file_id")
                        if saved_file_id and CLEANUP_AFTER_SHARE and link.get("status") != "completed":
                            self.client.delete_files([saved_file_id])

                        ShareLinkModel.update(
                            link["id"],
                            audit_status="failed",
                            status="canceled",
                            notes="审核未通过，已自动取消分享"
                        )

                    else:
                        ShareLinkModel.update(link["id"], audit_status=audit_status)
                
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
