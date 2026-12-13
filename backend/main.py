"""
115网盘分享链接管理工具 - FastAPI主应用
"""
import asyncio
import json
import base64
import logging
import threading
import time
from typing import Optional, List, Tuple, Dict, Any
from pathlib import Path
from datetime import datetime

from fastapi import FastAPI, UploadFile, File, HTTPException, BackgroundTasks, Request
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel
from pathlib import Path as _Path

from config import APP_HOST, APP_PORT, APP_DEBUG, UPLOAD_DIR, STRM_DIR
from database import (init_db, ShareLinkModel, TaskModel, SettingsModel,
                      MediaModel, WebDAVConnectionModel, TmdbMetaModel)
from p115_client import P115Client, extract_115_links_from_text
from task_service import task_service
from play_service import resolve_play_url
import ai_service
import ai_chat_service
import qq_service
import tmdb_service
import cleanup_service
import library_service
import category_rules
import pansou_service
from ai_service import regex_parse
from webdav_server import handle_dav, get_dav_credentials, dav_enabled
from webdav_client import WebDAVClient

# 全局单例客户端
_global_client: Optional[P115Client] = None
logger = logging.getLogger("uvicorn.error")
# 当前扫码会话的完整token（含uid/time/sign）
_current_qr_payload: Optional[dict] = None
_qr_polling_thread: Optional[threading.Thread] = None
_qr_login_result: dict = {"status": "waiting", "message": ""}


def get_client() -> P115Client:
    """获取全局客户端实例"""
    global _global_client
    if _global_client is None:
        cookies = P115Client.load_cookies()
        if cookies:
            _global_client = P115Client(cookies)
        else:
            _global_client = P115Client()
    return _global_client


def set_client(client: P115Client):
    """设置全局客户端"""
    global _global_client
    _global_client = client


def _poll_qr_status(payload: dict):
    """后台轮询二维码状态（get/status/ 为约30秒的长轮询），扫码成功后自动完成登录"""
    global _global_client, _qr_login_result
    # 二维码有效期约5分钟；长轮询单次最长约40秒，轮询12次足够覆盖
    for _ in range(12):
        try:
            client = get_client()
            status_resp = client.check_qrcode_status(payload)
            # 状态可能在顶层 status 或 data.status 中返回，做兼容处理
            status = status_resp.get("status")
            if status is None:
                status = status_resp.get("data", {}).get("status") if isinstance(status_resp.get("data"), dict) else None

            if status == 2:
                login_resp = client.login_by_qrcode(payload.get("uid", ""))
                if login_resp.get("state"):
                    set_client(client)
                    task_service.client = client
                    task_service.ensure_monitoring()
                    _qr_login_result = {"status": "logged_in", "message": "登录成功"}
                    return
                else:
                    _qr_login_result = {"status": "failed", "message": login_resp.get("message") or login_resp.get("error") or "登录失败"}
                    return
            elif status == -1:
                _qr_login_result = {"status": "expired", "message": "二维码已过期，请刷新重试"}
                return
            elif status == -2:
                _qr_login_result = {"status": "canceled", "message": "已取消登录"}
                return
            elif status == 1:
                _qr_login_result = {"status": "scanned", "message": "已扫码，请在手机上确认"}
            else:
                # 无 status 字段（长轮询超时仍在等待）或状态0
                if status_resp.get("state") is False and ("过期" in str(status_resp.get("message", ""))):
                    _qr_login_result = {"status": "expired", "message": "二维码已过期，请刷新重试"}
                    return
                _qr_login_result = {"status": "waiting", "message": ""}
        except Exception:
            _qr_login_result = {"status": "waiting", "message": ""}
        time.sleep(1)
    _qr_login_result = {"status": "expired", "message": "二维码已过期，请刷新重试"}


# 初始化FastAPI应用
app = FastAPI(title="115网盘分享链接管理工具", version="1.0.0")
# 全站响应压缩：媒体列表约 480KB → 30KB，Element Plus 1MB → 300KB
app.add_middleware(GZipMiddleware, minimum_size=1024)

# 使用绝对路径，确保从任何目录启动都能找到文件
BASE_DIR = Path(__file__).parent.parent
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "frontend" / "static")), name="static")


@app.middleware("http")
async def static_no_cache(request, call_next):
    # 静态资源（JS/CSS）每次用 ETag 校验：没变走 304，变了才重下。
    # 防止旧版 app.js 被浏览器启发式长期缓存，导致手机拿到过期代码。
    resp = await call_next(request)
    if request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


class LoginRequest(BaseModel):
    cookies: Optional[str] = None


class ProcessLinksRequest(BaseModel):
    text: str
    target_cid: Optional[str] = None   # 转存目标目录 A 的 cid
    library_cid: Optional[str] = None  # 整理目标目录 B 的 cid（为空则不刮削整理，直接分享原文件）
    share_as_folder: bool = True       # 按作品整目录分享（剔除违规集）；false=逐文件分享
    strm_upload: Optional[bool] = None # 是否同步上传 STRM 到 115；None=沿用 settings 配置
    strm_upload_cid: Optional[str] = None  # 115 上的 STRM 根目录 cid（传入则持久化到 settings）


class CleanupRequest(BaseModel):
    dry_run: bool = True
    extra_states: Optional[List[int]] = None  # 额外清理状态，如 [7] 连已过期一起取消


class LibraryOrganizeRequest(BaseModel):
    sources: List[str]                      # 源目录（cid 或绝对路径）
    library_cid: str                        # 视频根目录 cid（整理后作品文件夹放这里）
    dry_run: bool = False                   # 默认正式执行；true=只出计划不动网盘
    delete_after: Optional[bool] = None     # 分享成功后删作品文件夹（=删源）；None=跟随全局「保留源文件」设置


class LibraryConfigRequest(BaseModel):
    sources: Optional[str] = None           # 源目录列表（每行一个）
    library_cid: Optional[str] = None       # 视频根目录 cid
    dry_run: Optional[bool] = None          # 是否预演
    delete_after: Optional[bool] = None     # 分享成功后是否删作品文件夹（删源）
    dir_template: Optional[str] = None      # 作品目录名模板
    episode_template: Optional[str] = None  # 剧集文件名模板
    movie_template: Optional[str] = None     # 电影文件名模板


@app.on_event("startup")
async def startup_event():
    init_db()
    if task_service.init_client():
        task_service.start_monitoring()
    # QQ 机器人网关（与 115 登录无关，已绑定才连）
    try:
        await qq_service.start()
    except Exception as e:
        logger.warning("QQ 网关启动失败: %s", e)


@app.on_event("shutdown")
async def shutdown_event():
    task_service.stop_monitoring()
    try:
        qq_service.stop()
    except Exception:
        pass


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = Path(__file__).parent.parent / "frontend" / "templates" / "index.html"
    content = html_path.read_text(encoding="utf-8")
    # 给本地静态资源注入版本号（基于文件修改时间），避免浏览器命中旧缓存导致功能不生效
    static_dir = Path(__file__).parent.parent / "frontend" / "static"
    import re
    def _ver(m):
        rel = m.group(1)
        f = static_dir / rel
        try:
            return f'href="/static/{rel}?v={int(f.stat().st_mtime)}"'
        except OSError:
            return m.group(0)
    content = re.sub(r'href="/static/([^"]+\.css)"', _ver, content)
    def _ver_js(m):
        rel = m.group(1)
        f = static_dir / rel
        try:
            return f'src="/static/{rel}?v={int(f.stat().st_mtime)}"'
        except OSError:
            return m.group(0)
    content = re.sub(r'src="/static/([^"]+\.js)"', _ver_js, content)
    # HTML 不缓存，确保改完前端立刻生效，避免用户看到旧的 {{ }} 模板
    return HTMLResponse(content=content, headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"})


# ============ 登录相关接口 ============

@app.get("/api/auth/qrcode")
async def get_qrcode():
    """获取登录二维码"""
    global _current_qr_payload, _qr_polling_thread, _qr_login_result
    try:
        client = get_client()
        token_resp = client.get_qrcode_token()

        if not token_resp.get("state"):
            raise HTTPException(status_code=500, detail="获取二维码失败")

        token_data = token_resp["data"]
        uid = token_data["uid"]
        qrcode_image = client.get_qrcode_image(uid)
        qrcode_base64 = base64.b64encode(qrcode_image).decode()

        # 保存完整 payload（uid/time/sign），轮询状态接口需要全部参数
        _current_qr_payload = {
            "uid": uid,
            "time": token_data.get("time"),
            "sign": token_data.get("sign"),
        }
        _qr_login_result = {"status": "waiting", "message": ""}
        _qr_polling_thread = threading.Thread(target=_poll_qr_status, args=(_current_qr_payload,), daemon=True)
        _qr_polling_thread.start()

        return {
            "success": True,
            "data": {
                "token": uid,
                "qrcode": f"data:image/png;base64,{qrcode_base64}"
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/auth/qrcode/status")
async def check_qr_login_status():
    """检查扫码登录结果（后端自动轮询）"""
    return {
        "success": True,
        "data": _qr_login_result
    }


@app.post("/api/auth/cookie")
async def login_by_cookie(request: LoginRequest):
    """通过Cookie登录"""
    try:
        if not request.cookies:
            raise HTTPException(status_code=400, detail="请提供Cookie")

        client = P115Client()
        client.login_by_cookie(request.cookies)

        if not client.check_login():
            raise HTTPException(status_code=400, detail="Cookie无效或已过期")

        set_client(client)
        task_service.client = client
        task_service.ensure_monitoring()

        return {
            "success": True,
            "data": {"message": "登录成功"}
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/auth/status")
async def check_auth_status():
    """检查登录状态"""
    try:
        client = get_client()
        if client and client.cookies:
            is_logged_in = client.check_login()
            if is_logged_in:
                user_info = client.get_user_info()
                return {
                    "success": True,
                    "data": {
                        "logged_in": True,
                        "user": user_info.get("data", {})
                    }
                }

        return {
            "success": True,
            "data": {"logged_in": False}
        }
    except Exception:
        return {
            "success": True,
            "data": {"logged_in": False}
        }


@app.get("/api/directories")
async def list_directories(cid: str = "0"):
    """列出目录"""
    try:
        client = get_client()
        if not client.cookies:
            raise HTTPException(status_code=400, detail="请先登录115账号")
        
        result = client.list_files(cid=cid, offset=0, limit=100)
        if result.get("state"):
            data = result.get("data", [])
            # 只返回目录
            directories = [d for d in data if d.get("fid") is None or d.get("is_directory")]
            return {"success": True, "data": directories}
        else:
            raise HTTPException(status_code=500, detail="获取目录列表失败")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 分享链接处理接口 ============

@app.post("/api/links/extract")
async def extract_links(file: UploadFile = File(...)):
    """从上传的文件中提取115分享链接"""
    try:
        file_path = UPLOAD_DIR / file.filename
        content = await file.read()
        file_path.write_bytes(content)

        text = content.decode("utf-8", errors="ignore")
        links = extract_115_links_from_text(text)

        return {
            "success": True,
            "data": {
                "count": len(links),
                "links": [
                    {
                        "original_link": link[0],
                        "share_code": link[1],
                        "receive_code": link[2]
                    }
                    for link in links
                ]
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/links/process")
async def process_links(request: ProcessLinksRequest):
    """处理分享链接：转存、分享、生成STRM"""
    try:
        client = get_client()
        if not client.cookies:
            raise HTTPException(status_code=400, detail="请先登录115账号")

        links = extract_115_links_from_text(request.text)

        if not links:
            raise HTTPException(status_code=400, detail="未找到有效的115分享链接")

        task_id = TaskModel.create("process_links", total=len(links))

        link_dicts = [
            {
                "original_link": link[0],
                "share_code": link[1],
                "receive_code": link[2]
            }
            for link in links
        ]

        # 整理目录 B：支持 cid 或绝对路径，解析失败则不整理（旧行为）
        library_cid = None
        if request.library_cid and request.library_cid.strip():
            try:
                library_cid = library_service.resolve_cid(client, request.library_cid.strip())
            except ValueError as e:
                logger.warning(f"整理目录解析失败，跳过刮削整理: {e}")

        # STRM 上传到 115：本次显式开关覆盖 settings（仅本次任务生效）
        if request.strm_upload is not None:
            SettingsModel.set("strm_upload_enabled", "1" if request.strm_upload else "0")

        # 使用asyncio.create_task在同一个事件循环中执行
        asyncio.create_task(task_service.process_share_links(
            task_id, link_dicts, target_cid=request.target_cid,
            library_cid=library_cid, share_as_folder=request.share_as_folder))

        return {
            "success": True,
            "data": {
                "task_id": task_id,
                "link_count": len(links),
                "message": f"开始处理 {len(links)} 个链接"
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/tasks/{task_id}")
async def get_task_status(task_id: int):
    """获取任务状态"""
    try:
        task = TaskModel.get(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")

        return {
            "success": True,
            "data": task
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 分享链接管理接口 ============

@app.get("/api/links")
async def list_links(
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0
):
    """获取分享链接列表"""
    try:
        links = ShareLinkModel.list_all(status=status, limit=limit, offset=offset)
        total = ShareLinkModel.count(status=status)

        return {
            "success": True,
            "data": {
                "links": links,
                "total": total,
                "limit": limit,
                "offset": offset
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/links/export")
async def export_links(format: str = "csv"):
    """导出分享链接"""
    try:
        links = ShareLinkModel.list_all(limit=10000)

        if format == "csv":
            import csv
            import io

            output = io.StringIO()
            writer = csv.writer(output)

            writer.writerow([
                "ID", "原始链接", "分享码", "提取码", "文件名", "文件大小",
                "状态", "我的分享链接", "审核状态", "STRM路径", "创建时间"
            ])

            for link in links:
                writer.writerow([
                    link.get("id"),
                    link.get("original_link"),
                    link.get("share_code"),
                    link.get("receive_code"),
                    link.get("file_name"),
                    link.get("file_size"),
                    link.get("status"),
                    link.get("my_share_link"),
                    link.get("audit_status"),
                    link.get("strm_path"),
                    link.get("created_at")
                ])

            export_path = UPLOAD_DIR / f"export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            export_path.write_text(output.getvalue(), encoding="utf-8-sig")

            return FileResponse(
                export_path,
                media_type="text/csv",
                filename=f"115_links_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            )

        elif format == "json":
            export_path = UPLOAD_DIR / f"export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            export_path.write_text(json.dumps(links, ensure_ascii=False, indent=2), encoding="utf-8")

            return FileResponse(
                export_path,
                media_type="application/json",
                filename=f"115_links_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
            )

        else:
            raise HTTPException(status_code=400, detail="不支持的导出格式")

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/links/{link_id}")
async def get_link(link_id: int):
    """获取单个分享链接详情"""
    try:
        link = ShareLinkModel.get(link_id)
        if not link:
            raise HTTPException(status_code=404, detail="链接不存在")

        return {
            "success": True,
            "data": link
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/links/{link_id}")
async def delete_link(link_id: int):
    """删除分享链接"""
    try:
        link = ShareLinkModel.get(link_id)
        if not link:
            raise HTTPException(status_code=404, detail="链接不存在")

        strm_path = link.get("strm_path")
        if strm_path and Path(strm_path).exists():
            Path(strm_path).unlink()

        ShareLinkModel.delete(link_id)

        return {
            "success": True,
            "data": {"message": "删除成功"}
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/links/batch-delete")
async def batch_delete_links(request: dict):
    """批量删除分享链接（连带删除 STRM 文件）。body: {"ids": [...]}"""
    ids = request.get("ids") or []
    if not ids:
        raise HTTPException(status_code=400, detail="ids 不能为空")
    ok = fail = 0
    for lid in ids:
        try:
            link = ShareLinkModel.get(lid)
            if not link:
                fail += 1
                continue
            strm_path = link.get("strm_path")
            if strm_path and Path(strm_path).exists():
                try:
                    Path(strm_path).unlink()
                except OSError:
                    pass
            ShareLinkModel.delete(lid)
            ok += 1
        except Exception:
            fail += 1
    return {"success": True, "data": {"ok": ok, "fail": fail}}


# ============ STRM相关接口 ============

# --- 模式与重生成（必须注册在 /api/strm/{filename} 之前，避免 mode 被当成文件名） ---

class StrmModeRequest(BaseModel):
    mode: Optional[str] = None  # redirect | direct
    external_base_url: Optional[str] = None
    strm_upload_enabled: Optional[bool] = None   # 是否同步上传 STRM 到 115
    strm_upload_cid: Optional[str] = None        # 115 上的 STRM 根目录 cid
    cleanup_after_share: Optional[bool] = None   # 分享成功后是否删网盘源（默认不删）
    # 转存 / 整理配置（在设置侧栏编辑，持久化，刷新不丢）
    target_cid: Optional[str] = None             # 转存目录 A 的 cid（空=根目录）
    library_cid: Optional[str] = None            # 整理目标目录 B 的 cid
    auto_organize: Optional[bool] = None         # 转存后是否自动刮削整理
    share_as_folder: Optional[bool] = None       # 整目录分享（剔违规集）
    own_share_transfer: Optional[bool] = None    # 开=转存到自己的盘再生成分享；关=不转存直出 STRM
    strm_probe_enabled: Optional[bool] = None    # STRM 失效巡检开关
    strm_probe_interval: Optional[int] = None    # STRM 失效巡检周期（秒）


@app.get("/api/strm/mode")
async def get_strm_mode():
    return {
        "success": True,
        "data": {
            "mode": SettingsModel.get("strm_mode", "redirect"),
            "external_base_url": SettingsModel.get("external_base_url", ""),
            "external_base_url_auto": task_service._external_base(),
            "strm_upload_enabled": SettingsModel.get("strm_upload_enabled", "0") == "1",
            "strm_upload_cid": SettingsModel.get("strm_upload_cid", ""),
            "cleanup_after_share": task_service._cleanup_after_share(),
            "target_cid": SettingsModel.get("target_cid", "") or "",
            "library_cid": SettingsModel.get("library_cid", "") or "",
            "auto_organize": SettingsModel.get("auto_organize", "1") == "1",
            "share_as_folder": SettingsModel.get("share_as_folder", "1") == "1",
            "own_share_transfer": task_service._own_share_transfer(),
            "strm_probe_enabled": SettingsModel.get("strm_probe_enabled", "1") != "0",
            "strm_probe_interval": int(SettingsModel.get("strm_probe_interval", "3600") or 3600),
        },
    }


@app.post("/api/strm/mode")
async def set_strm_mode(request: StrmModeRequest):
    if request.mode is not None:
        if request.mode not in ("redirect", "direct"):
            raise HTTPException(status_code=400, detail="mode 必须是 redirect 或 direct")
        SettingsModel.set("strm_mode", request.mode)
    if request.external_base_url is not None:
        SettingsModel.set("external_base_url", request.external_base_url.strip())
    if request.strm_upload_enabled is not None:
        SettingsModel.set("strm_upload_enabled", "1" if request.strm_upload_enabled else "0")
    if request.strm_upload_cid is not None:
        SettingsModel.set("strm_upload_cid", request.strm_upload_cid.strip())
    if request.cleanup_after_share is not None:
        SettingsModel.set("cleanup_after_share", "1" if request.cleanup_after_share else "0")
    if request.target_cid is not None:
        SettingsModel.set("target_cid", request.target_cid.strip())
    if request.library_cid is not None:
        SettingsModel.set("library_cid", request.library_cid.strip())
    if request.auto_organize is not None:
        SettingsModel.set("auto_organize", "1" if request.auto_organize else "0")
    if request.share_as_folder is not None:
        SettingsModel.set("share_as_folder", "1" if request.share_as_folder else "0")
    if request.own_share_transfer is not None:
        SettingsModel.set("own_share_transfer",
                          "1" if request.own_share_transfer else "0")
    if request.strm_probe_enabled is not None:
        SettingsModel.set("strm_probe_enabled",
                          "1" if request.strm_probe_enabled else "0")
    if request.strm_probe_interval is not None:
        SettingsModel.set("strm_probe_interval", str(max(600, int(request.strm_probe_interval))))
    return {"success": True, "data": {"message": "已保存，点「重新生成全部」让存量 STRM 按新模式重写"}}


@app.post("/api/strm/probe")
async def probe_strm(repair: bool = True):
    """手动触发 STRM 失效巡检（不转存入库的 STRM 依赖别人的分享）。"""
    import strm_probe_service
    try:
        r = await strm_probe_service.run_probe(
            limit_repair=3 if repair else 0)
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("STRM 失效巡检失败")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/strm/sync")
async def sync_strm():
    """手动触发 STRM 巡检：本地 STRM 与 115 媒体库比对，缺失的自动补传。

    后台也会定时跑（STRM_SYNC_INTERVAL，默认 10 分钟），这个接口是给
    用户「刚整理完想立刻补齐」用的。
    """
    import asyncio as _asyncio
    try:
        result = await _asyncio.to_thread(task_service.sync_strm_to_115)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("STRM 巡检失败")
        raise HTTPException(status_code=500, detail=str(e))
    return {"success": True, "data": result}


@app.post("/api/strm/regenerate/{link_id}")
async def regenerate_strm(link_id: int):
    """按当前模式重新生成一条 STRM"""
    link = ShareLinkModel.get(link_id)
    if not link:
        raise HTTPException(status_code=404, detail="记录不存在")
    pickcode = link.get("saved_pickcode") or ""
    # 不转存记录（status=linked）没有自己的网盘文件，只能写 302 播放地址
    linked = (link.get("status") == "linked") or not (link.get("saved_file_id") or "").strip()
    try:
        if linked or (SettingsModel.get("strm_mode") or "").strip() == "redirect":
            task_service._generate_strm(link_id, "", link.get("file_name") or f"video_{link_id}",
                                        force_redirect=linked)
        elif pickcode:
            task_service._generate_strm(link_id, pickcode, link.get("file_name") or f"video_{link_id}")
        else:
            raise RuntimeError("无 pickcode，无法生成直链模式 STRM")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成失败: {e}")
    link = ShareLinkModel.get(link_id)
    return {"success": True, "data": {"strm_path": link.get("strm_path"), "file_name": link.get("file_name")}}


@app.post("/api/strm/batch-regenerate")
async def batch_regenerate_strm(request: dict):
    """批量重新生成 STRM：{"status": "completed"} 按状态，或 {"ids": [...]}"""
    ids = request.get("ids")
    if not ids:
        status = request.get("status") or "completed"
        rows = ShareLinkModel.list_all(status=status, limit=10000)
        ids = [r["id"] for r in rows]
    ok = fail = 0
    for lid in ids:
        try:
            link = ShareLinkModel.get(lid)
            if not link:
                continue
            pickcode = link.get("saved_pickcode") or ""
            linked = (link.get("status") == "linked") or not (link.get("saved_file_id") or "").strip()
            if linked or (SettingsModel.get("strm_mode") or "").strip() == "redirect" or pickcode:
                task_service._generate_strm(lid, pickcode, link.get("file_name") or f"video_{lid}",
                                            force_redirect=linked)
                ok += 1
            else:
                fail += 1
        except Exception:
            fail += 1
    return {"success": True, "data": {"ok": ok, "fail": fail, "total": len(ids)}}


# --- 文件列表 / 内容 ---

@app.get("/api/strm/list")
async def list_strm_files():
    """列出所有STRM文件"""
    try:
        strm_files = []
        for strm_path in STRM_DIR.glob("*.strm"):
            strm_files.append({
                "name": strm_path.name,
                "path": str(strm_path),
                "size": strm_path.stat().st_size,
                "created_at": datetime.fromtimestamp(strm_path.stat().st_ctime).isoformat()
            })

        return {
            "success": True,
            "data": strm_files
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/strm/{filename}")
async def get_strm_file(filename: str, raw: int = 0):
    """获取STRM文件内容；?raw=1 直接下载文件本体"""
    try:
        strm_path = STRM_DIR / filename
        if not strm_path.exists():
            raise HTTPException(status_code=404, detail="STRM文件不存在")

        if raw:
            return FileResponse(strm_path, media_type="text/plain", filename=filename)

        content = strm_path.read_text()

        return {
            "success": True,
            "data": {
                "filename": filename,
                "content": content
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 302 播放（外部播放器入口） ============

@app.get("/play/{link_id}")
@app.get("/play/{link_id}/{file_name}")
async def play_redirect(request: Request, link_id: int, file_name: str = "video.mp4",
                        media_id: Optional[int] = None, source: Optional[str] = None):
    """302 到真实播放直链。STRM/外部播放器直接打开这个地址即可播放。

    可选 query：
      - media_id=N  按该媒体条目的 play_source 设置取链（媒体库播放时带上）
      - source=auto|original|mine  本次强制指定来源（临时覆盖）

    ⚠️ 必须把**播放器的 User-Agent** 透传给取链逻辑：
       走自有网盘直链通道时，115 的 CDN 签名绑 UA（URL 里 f=1），
       播放器用别的 UA 请求 CDN 会 403。用同一个 UA 签名即可正常播放。
    """
    try:
        from urllib.parse import unquote
        fname = unquote(file_name) if file_name else "video.mp4"
        client = task_service.client or get_client()
        ua = request.headers.get("user-agent") if request is not None else None
        # 取链是同步 115 请求（可能多次重试）：必须进线程，否则 Emby 一次
        # 扫描几十个 STRM 就会把事件循环堵死（QQ 长连接同时断掉）
        result = await asyncio.to_thread(
            resolve_play_url, client, link_id, fname, ua,
            media_id, source)
        return RedirectResponse(result["url"], status_code=302)
    except LookupError:
        raise HTTPException(status_code=404, detail="记录不存在")
    except HTTPException:
        raise
    except Exception as e:
        # 底层解析/网络异常统一翻译成人话，避免播放器显示一串代码
        msg = str(e)
        if "Expecting value" in msg or "JSONDecode" in msg or "json" in msg.lower() and "expect" in msg.lower():
            msg = "115 接口返回异常（可能触发风控），请稍后重试；若持续失败请到 Web 端重新登录 115"
        elif not msg or len(msg) > 200:
            msg = "取播放地址失败，请稍后重试"
        raise HTTPException(status_code=502, detail=msg)


# ============ 播放历史 / 断点续播 ============

class PlayHistoryReport(BaseModel):
    media_id: int
    position: float = 0
    duration: float = 0


@app.post("/api/play/history")
async def play_history_report(body: PlayHistoryReport):
    """记录播放进度（前端播放器每 10 秒上报一次）。"""
    try:
        import play_history_service
        r = play_history_service.record(body.media_id, body.position, body.duration)
        if not r.get("success"):
            raise HTTPException(status_code=404, detail=r.get("message") or "媒体条目不存在")
        return r
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/play/history")
async def play_history_list():
    """播放历史清单：同一作品合并成一组（一张封面）。"""
    try:
        import play_history_service
        return {"success": True, "data": {"items": play_history_service.list_grouped()}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ⚠️ /work 必须定义在 /{media_id} 之前，否则 "work" 会被 int 路径参数吞成 422
@app.delete("/api/play/history/work")
async def play_history_delete_work(work_key: str):
    """移除一部作品的全部播放历史。"""
    try:
        import play_history_service
        return play_history_service.delete_work(work_key)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/play/history/{media_id}")
async def play_history_delete_entry(media_id: int):
    """移除单集（单条媒体）的播放历史。"""
    try:
        import play_history_service
        return play_history_service.delete_entry(media_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/play/history")
async def play_history_clear():
    """清空全部播放历史。"""
    try:
        import play_history_service
        return play_history_service.clear_all()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 播放来源开关 ============

class PlaySourceRequest(BaseModel):
    source: Optional[str] = None   # auto | original | mine


@app.get("/api/play/source")
async def get_play_source():
    """当前播放来源设置 + 各选项说明。"""
    from play_service import (PLAY_SOURCES, PLAY_SOURCE_LABELS,
                              PLAY_SOURCE_CHANNELS, get_play_source)
    src = get_play_source()
    return {
        "success": True,
        "data": {
            "source": src,
            "options": [
                {"value": v, "label": PLAY_SOURCE_LABELS.get(v, v),
                 "channels": list(PLAY_SOURCE_CHANNELS.get(v, ()))}
                for v in PLAY_SOURCES
            ],
        },
    }


@app.post("/api/play/source")
async def set_play_source(request: PlaySourceRequest):
    """保存播放来源设置。"""
    from play_service import set_play_source as _set
    try:
        src = _set(request.source or "")
        return {"success": True, "data": {"source": src, "message": "播放来源已保存"}}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ AI 识别 / 分类改名 ============

class AIConfigRequest(BaseModel):
    api_url: str = ""
    api_key: Optional[str] = None
    model: str = ""
    chat_model: Optional[str] = None


@app.get("/api/ai/config")
async def get_ai_config():
    cfg = ai_service.get_ai_config()
    key = cfg.get("api_key") or ""
    return {
        "success": True,
        "data": {
            "api_url": cfg.get("api_url", ""),
            "model": cfg.get("model", ""),
            "chat_model": SettingsModel.get("ai_chat_model", ""),
            "api_key_set": bool(key),
            "api_key_masked": (key[:6] + "****" + key[-4:]) if len(key) > 12 else ("****" if key else ""),
        },
    }


@app.post("/api/ai/config")
async def save_ai_config(request: AIConfigRequest):
    SettingsModel.set("ai_api_url", request.api_url.strip())
    if request.api_key is not None and "****" not in request.api_key:
        SettingsModel.set("ai_api_key", request.api_key.strip())
    SettingsModel.set("ai_model", request.model.strip())
    if request.chat_model is not None:
        SettingsModel.set("ai_chat_model", request.chat_model.strip())
    return {"success": True, "data": {"message": "AI 配置已保存"}}


@app.post("/api/ai/test")
async def test_ai():
    return await ai_service.test_connection()


@app.get("/api/ai/models")
async def list_ai_models():
    try:
        models = await ai_service.list_models()
        return {"success": True, "data": models}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/ai/recognize")
async def ai_recognize(request: dict):
    """识别文件名（预览，不改任何东西）。body: {"names": [...]}"""
    names = [n for n in (request.get("names") or []) if n]
    if not names:
        raise HTTPException(status_code=400, detail="names 不能为空")
    results = await ai_service.recognize_names(names[:100])
    return {"success": True, "data": results}


# ============ AI 助手（对话式管理） ============

class AiChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None
    model: Optional[str] = None


@app.post("/api/ai/chat")
async def ai_chat(request: AiChatRequest):
    """AI 助手对话入口（前端与 QQ 共用同一套逻辑）。

    破坏性操作不会直接执行，而是返回 needs_confirm=true + 计划清单，
    需要再调 /api/ai/chat/confirm 确认。
    model 可单独指定本次对话使用的模型（AI 助手独立切模型），留空用默认模型。
    """
    text = (request.message or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="message 不能为空")
    session_id = (request.session_id or "").strip() or "web:default"
    # 会话模型优先级：本次请求指定 > 「AI 助手」专属模型 > 默认模型
    model = (request.model or "").strip() or (SettingsModel.get("ai_chat_model", "") or "").strip()
    try:
        result = await ai_chat_service.handle_message(session_id, text, model=model or None)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("AI 助手对话失败")
        raise HTTPException(status_code=500, detail=str(e))
    return {"success": True, "data": result}


class AiChatConfirmRequest(BaseModel):
    plan_id: int
    confirm: bool = False


@app.post("/api/ai/chat/confirm")
async def ai_chat_confirm(request: AiChatConfirmRequest):
    """确认或拒绝一条待执行计划。confirm=true 才会真正执行。"""
    try:
        result = await ai_chat_service.confirm_plan(request.plan_id, bool(request.confirm))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("AI 助手确认计划失败")
        raise HTTPException(status_code=500, detail=str(e))
    return {"success": True, "data": result}


@app.get("/api/ai/chat/history")
async def ai_chat_history(session_id: str = "web:default"):
    """取会话历史（消息 + 计划状态）。"""
    try:
        return {"success": True, "data": ai_chat_service.get_history(session_id)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/ai/chat/history")
async def ai_chat_history_clear(session_id: str = "web:default"):
    """清空会话历史。"""
    try:
        return {"success": True, "data": ai_chat_service.clear_history(session_id)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ QQ 机器人（QQ 开放平台官方机器人） ============

@app.get("/api/qq/status")
async def qq_status():
    """QQ 机器人连接状态 / 是否已绑定 / 主人 openid。"""
    try:
        return {"success": True, "data": qq_service.get_status()}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/qq/qrcode")
async def qq_qrcode():
    """生成绑定二维码（扫码授权 QQ 机器人）。"""
    try:
        r = await qq_service.create_bind_task()
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/qq/qrcode/status")
async def qq_qrcode_status(task_id: str = ""):
    """轮询绑定结果。"""
    try:
        r = await qq_service.poll_bind_result(task_id)
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/qq/unbind")
async def qq_unbind():
    """解绑（清凭据 + 停网关）。"""
    try:
        return {"success": True, "data": qq_service.unbind()}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/qq/test")
async def qq_test():
    """发一条测试消息给主人（验证 token / 权限）。"""
    try:
        r = await qq_service.test_send()
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 追剧日历 ============

@app.get("/api/drama/notify")
async def drama_notify_get():
    """新集入库通知开关状态。"""
    try:
        import drama_service
        return {"success": True, "data": {"enabled": drama_service.notify_enabled()}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/drama/notify")
async def drama_notify_set(request: dict):
    """保存新集入库通知开关。body: {enabled: bool}"""
    try:
        import drama_service
        enabled = bool(request.get("enabled"))
        SettingsModel.set(drama_service.K_NOTIFY, "1" if enabled else "0")
        return {"success": True, "data": {"enabled": enabled}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/drama/list")
async def drama_list(status: Optional[str] = None):
    """追剧清单（含进度与下次检查时间的展示文案）。"""
    try:
        import drama_service
        items = drama_service.list_follows(status=(status or "").strip() or None)
        return {"success": True, "data": {"items": items, "count": len(items)}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/drama/add")
async def drama_add(request: dict):
    """添加追剧。body: {title, season?, tmdb_id?, update_weekday?, total_episodes?, update_time?}"""
    try:
        import drama_service
        title = str(request.get("title") or "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="title 不能为空")
        item = await drama_service.add_follow(
            title=title,
            season=request.get("season") or 1,
            tmdb_id=str(request.get("tmdb_id") or ""),
            update_weekday=request.get("update_weekday"),
            total_episodes=request.get("total_episodes"),
            update_time=str(request.get("update_time") or drama_service.DEFAULT_UPDATE_TIME),
        )
        return {"success": True, "data": item}
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/drama/{drama_id}/update")
async def drama_update(drama_id: int, request: dict):
    """修改追剧配置。body: {update_weekday?, update_time?, total_episodes?, status?, season?}"""
    try:
        import drama_service
        from database import DramaModel
        follow = DramaModel.get(drama_id)
        if not follow:
            raise HTTPException(status_code=404, detail="追剧记录不存在")
        patch: Dict[str, Any] = {}
        if "update_weekday" in request:
            raw = request.get("update_weekday")
            try:
                wd = int(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                wd = None
            patch["update_weekday"] = wd if (wd and 1 <= wd <= 7) else None
        if request.get("update_time"):
            patch["update_time"] = str(request["update_time"]).strip()
        if "total_episodes" in request:
            raw = request.get("total_episodes")
            try:
                total = int(raw) if raw not in (None, "") else None
            except (TypeError, ValueError):
                total = None
            patch["total_episodes"] = total if (total and total > 0) else None
        if request.get("status"):
            st = str(request["status"]).strip().lower()
            if st not in (drama_service.STATUS_ACTIVE, drama_service.STATUS_PAUSED):
                raise HTTPException(status_code=400, detail="status 只能是 active / paused")
            patch["status"] = st
        if request.get("season") not in (None, ""):
            try:
                patch["season"] = max(1, int(request["season"]))
            except (TypeError, ValueError):
                pass
        DramaModel.update(drama_id, **patch)
        follow = DramaModel.get(drama_id) or follow
        # 配置变了（周几/时刻/季）→ 重算下次检查时间
        await drama_service.async_refresh_air_dates(follow)
        follow = DramaModel.get(drama_id) or follow
        drama_service._sync_progress(follow)
        follow = DramaModel.get(drama_id) or follow
        return {"success": True, "data": drama_service.decorate(follow)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/drama/{drama_id}/check")
async def drama_check(drama_id: int):
    """立即检查一次（同步返回结果，前端转圈等）。"""
    try:
        import drama_service
        from database import DramaModel
        follow = DramaModel.get(drama_id)
        if not follow:
            raise HTTPException(status_code=404, detail="追剧记录不存在")
        if not get_client().cookies:
            raise HTTPException(status_code=400, detail="115 未登录")
        r = await drama_service.check_follow(follow, force=True)
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/drama/{drama_id}/refresh")
async def drama_refresh(drama_id: int):
    """重拉 TMDB 播出日期并重算下次检查时间。"""
    try:
        import drama_service
        from database import DramaModel
        follow = DramaModel.get(drama_id)
        if not follow:
            raise HTTPException(status_code=404, detail="追剧记录不存在")
        r = await drama_service.async_refresh_air_dates(follow)
        follow = DramaModel.get(drama_id) or follow
        drama_service._sync_progress(follow)
        follow = DramaModel.get(drama_id) or follow
        return {"success": True, "data": {
            "item": drama_service.decorate(follow),
            "episodes": len(r.get("air_dates") or []),
            "next_air_date": r.get("next_air_date"),
            "next_check_at": r.get("next_check_at"),
        }}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/drama/{drama_id}")
async def drama_delete(drama_id: int):
    """移除追剧（只删追剧配置，不动媒体库/分享/网盘文件）。"""
    try:
        from database import DramaModel
        follow = DramaModel.get(drama_id)
        if not follow:
            raise HTTPException(status_code=404, detail="追剧记录不存在")
        DramaModel.delete(drama_id)
        return {"success": True, "data": {"id": drama_id, "title": follow.get("title")}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/ai/rename-links")
async def ai_rename_links(request: dict):
    """对分享链接记录执行 AI 改名：重命名 STRM 文件 + 更新链接记录 + 同步媒体库。
    body: {"link_ids": [...], "apply_library": true}

    防超负荷：AI 识别一次批量提交（原本逐条调 = N 次请求），
    TMDB 刮削靠 tmdb_service 的缓存 + 节流控制频率。

    实现已下沉到 ai_chat_service.rename_links（AI 助手复用同一份），返回结构不变。
    """
    link_ids = request.get("link_ids") or []
    if not link_ids:
        raise HTTPException(status_code=400, detail="link_ids 不能为空")
    try:
        results = await ai_chat_service.rename_links(
            link_ids,
            apply_library=bool(request.get("apply_library", True)),
            scrape=bool(request.get("scrape", True)))
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("AI 批量改名失败")
        raise HTTPException(status_code=500, detail=str(e))
    return {"success": True, "data": results}


def _sanitize_filename(name: str) -> str:
    import re as _re
    return _re.sub(r'[\\/:*?"<>|]', " ", name).strip()


# ============ TMDB 识别 / 刮削 ============

class TMDBConfigRequest(BaseModel):
    api_key: Optional[str] = None
    proxy: Optional[str] = None
    language: Optional[str] = None
    enabled: Optional[bool] = None


@app.get("/api/tmdb/config")
async def get_tmdb_config():
    cfg = tmdb_service.get_tmdb_config()
    key = cfg.get("api_key") or ""
    return {
        "success": True,
        "data": {
            "api_key_set": bool(key),
            "api_key_masked": (key[:6] + "****" + key[-4:]) if len(key) > 12 else ("****" if key else ""),
            "proxy": cfg.get("proxy", ""),
            "language": cfg.get("language", "zh-CN"),
            "enabled": tmdb_service.tmdb_enabled(),
        },
    }


@app.post("/api/tmdb/config")
async def save_tmdb_config(request: TMDBConfigRequest):
    if request.api_key is not None and "****" not in request.api_key:
        SettingsModel.set("tmdb_api_key", request.api_key.strip())
    if request.proxy is not None:
        SettingsModel.set("tmdb_proxy", request.proxy.strip())
    if request.language is not None:
        SettingsModel.set("tmdb_language", request.language.strip() or "zh-CN")
    if request.enabled is not None:
        SettingsModel.set("tmdb_enabled", "1" if request.enabled else "0")
    # 语言/Key 变了 → 缓存键失效，直接清空
    tmdb_service.clear_cache()
    return {"success": True, "data": {"message": "TMDB 配置已保存"}}


@app.post("/api/tmdb/test")
async def test_tmdb():
    return await tmdb_service.test_connection()


async def _tmdb_enrich(info: dict, scrape: bool = True) -> dict:
    """把 TMDB 刮削结果合并进 AI/正则识别结果 info（有 key 且启用时）。"""
    return await ai_service.enrich_with_tmdb(info, scrape=scrape)


@app.post("/api/media/{media_id}/scrape")
async def media_scrape_one(media_id: int):
    """对单条媒体条目做 TMDB 刮削（中文名/海报/简介/评分），不改 STRM 文件名。"""
    item = MediaModel.get(media_id)
    if not item:
        raise HTTPException(status_code=404, detail="条目不存在")
    t = await tmdb_service.scrape(item.get("name") or "", item.get("year"), item.get("category"))
    if not t:
        return {"success": False, "data": {"message": "TMDB 未命中（检查 Key/代理，或标题太特殊）"}}
    cat = category_rules.classify_by_genres(t.get("genres") or [],
                                            t.get("media_type") or "movie",
                                            t.get("name") or item.get("name") or "",
                                            t.get("keywords") or [])
    if not (t.get("genres") or []):
        cat = t.get("media_type") or item.get("category")
    MediaModel.update(media_id, name=t["name"], year=t.get("year"),
                      category=cat,
                      poster_url=t.get("poster_url") or None, overview=t.get("overview") or None,
                      rating=t.get("rating"), tmdb_id=t.get("tmdb_id") or None,
                      original_name=t.get("original_name") or None,
                      identify_source="tmdb")
    _save_tmdb_meta(t)
    return {"success": True, "data": t}


@app.get("/api/tmdb/search")
async def tmdb_search(q: str = "", limit: int = 12):
    """用户手动搜 TMDB：返回候选列表（不自动选最佳），供「重新识别」弹窗选择绑定。"""
    if not (q or "").strip():
        return {"success": True, "data": []}
    if not tmdb_service.tmdb_enabled():
        return {"success": False, "data": {"message": "请先在设置里配置 TMDB Key"}}
    cands = await tmdb_service.search_candidates(q, limit=limit)
    if cands is None:
        return {"success": False, "data": {"message": "TMDB 搜索请求失败（代理/网络超时），请重试"}}
    return {"success": True, "data": cands}


@app.post("/api/media/{media_id}/bind")
async def media_bind_tmdb(media_id: int, body: dict):
    """把某条媒体（及同作品所有行）绑定到指定 TMDB id：拉详情 → 写回元数据。

    body: {"tmdb_id": "67063", "media_type": "tv"}  （media_type 可选，缺省按分类推）
    用于用户在搜索弹窗里手动选定一个结果纠正误识别。
    """
    tid = str((body or {}).get("tmdb_id") or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="缺少 tmdb_id")
    group = MediaModel.get_work_group(media_id)
    if not group:
        raise HTTPException(status_code=404, detail="条目不存在")
    sample = group[0]
    media_type = (body or {}).get("media_type") or (
        "tv" if sample.get("category") in ("tv", "anime", "variety", "cartoon", "doc") else "movie")
    t = await tmdb_service.detail_by_id(tid, media_type=media_type)
    if not t:
        return {"success": False, "data": {"message": "TMDB 未返回该 id 的详情"}}
    cat = category_rules.classify_by_genres(t.get("genres") or [],
                                            t.get("media_type") or media_type,
                                            t.get("name") or sample.get("name") or "",
                                            t.get("keywords") or [])
    if not (t.get("genres") or []):
        cat = t.get("media_type") or sample.get("category")
    # 绑定到同作品全部行（保留各行的 season/episode/source 等单集信息）
    for it in group:
        MediaModel.update(it["id"], name=t["name"], year=t.get("year"), category=cat,
                          poster_url=t.get("poster_url") or None,
                          overview=t.get("overview") or None,
                          rating=t.get("rating"), tmdb_id=t.get("tmdb_id") or None,
                          original_name=t.get("original_name") or None,
                          identify_source="tmdb")
    _save_tmdb_meta(t)
    return {"success": True, "data": {"name": t.get("name"), "year": t.get("year"),
                                      "category": cat, "rows": len(group),
                                      "total_episodes": t.get("total_episodes")}}


def _save_tmdb_meta(t: dict) -> None:
    """把刮削/详情结果里的作品级字段存进 tmdb_meta（按 tmdb_id）。"""
    if not t or not t.get("tmdb_id"):
        return
    TmdbMetaModel.upsert(
        t["tmdb_id"],
        total_episodes=t.get("total_episodes"),
        total_seasons=t.get("total_seasons"),
        last_episode=t.get("last_episode"),
        origin_country=t.get("origin_country"),
    )


@app.get("/api/media/{media_id}/tmdb-meta")
async def media_tmdb_meta(media_id: int):
    """取某条媒体所属作品的 TMDB 总集数/总季数/最新一集。

    已抓取过（tmdb_meta 有行）直接返回，0 出网；未抓取则用 tmdb_id 调
    detail_by_id（带 single-flight + 7 天缓存）后落库再返回。前端详情弹窗
    打开时静默调用，不阻塞 UI。
    """
    item = MediaModel.get(media_id)
    if not item:
        raise HTTPException(status_code=404, detail="条目不存在")
    tid = (item.get("tmdb_id") or "").strip()
    if not tid:
        return {"success": False, "data": {"message": "该作品尚未绑定 TMDB"}}
    cached = TmdbMetaModel.get(tid)
    # 缓存命中且已有地区 → 直接返回（0 出网）。
    # origin_country 为空（旧数据加列前抓的）→ 重取一次补全，走 7 天缓存不重复出网。
    if cached and (cached.get("origin_country") or "").strip():
        return {"success": True, "data": cached}
    media_type = "tv" if item.get("category") in (
        "tv", "anime", "variety", "cartoon", "doc") else "movie"
    t = await tmdb_service.detail_by_id(tid, media_type=media_type)
    if not t:
        # 负缓存已记，但仍写一行标记「已抓取」避免反复出网
        TmdbMetaModel.upsert(tid)
        return {"success": False, "data": {"message": "TMDB 未返回详情"}}
    _save_tmdb_meta(t)
    return {"success": True, "data": TmdbMetaModel.get(tid)}


@app.post("/api/media/scrape-all")
async def media_scrape_all(request: dict = None):
    """批量 TMDB 刮削：优先刮没有海报的条目。

    body: {"limit": 50, "exclude_ids": [..], "reclassify": false}
      - limit: 本次最多处理多少行（前端分批调用，每批刷新 UI）
      - exclude_ids: 已处理过仍没刮到的行，前端在后续批次里排除，避免反复打接口
      - reclassify=True 时，连已有封面的老条目也重刮（只为把 movie/tv 两分类
        重新判定成六分类）

    返回 data = {"ok", "fail", "total", "remaining", "missed": [{id,name,category,year}]}
      - remaining: 除本批外还剩多少缺海报的行（前端据此决定是否继续下一批）
      - missed: 本批没刮到的条目名（给用户解释「为什么还是灰的」）

    防限流：
      - 同名同年的条目只刮一次（一部剧 50 集共用一份结果），其余直接套用。
      - 名字查不到时做两级兜底，避免衍生单期/特辑整批出网又全灭：
          1) 同来源链接下已有海报的行（整目录分享里个别文件解析异常）
          2) 库内已有作品名是当前标题前缀（「非正式会谈特别节目…」→《非正式会谈》）
      - 每次出网间隔由 tmdb_service._throttle 统一控制。
    """
    body = request or {}
    limit = int(body.get("limit") or 50)
    reclassify = bool(body.get("reclassify"))
    exclude_ids = {int(x) for x in (body.get("exclude_ids") or []) if str(x).isdigit()}
    items = MediaModel.list_all(limit=20000)
    if reclassify:
        pool = [it for it in items
                if not it.get("poster_url") or it.get("category") in ("movie", "tv")]
    else:
        pool = [it for it in items if not it.get("poster_url")]
    todo = [it for it in pool if it["id"] not in exclude_ids][:limit]
    remaining = max(0, len(pool) - len(exclude_ids) - len(todo))

    # 兜底素材：已有海报且已识别作品的行
    parent_by_link: Dict[int, Dict[str, Any]] = {}
    named_works: List[Dict[str, Any]] = []
    for it in items:
        if not (it.get("poster_url") and it.get("tmdb_id")):
            continue
        lid = it.get("source_link_id")
        if lid:
            parent_by_link.setdefault(lid, it)
        nm = (it.get("name") or "").strip()
        if len(nm) >= 3:
            named_works.append({"name": nm, "row": it})
    # 长名字优先，避免短名抢先匹配（「非正式」类前缀太长会误伤，这里只认整名前缀）
    named_works.sort(key=lambda x: -len(x["name"]))

    def inherit_parent(it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        parent = parent_by_link.get(it.get("source_link_id"))
        if not parent:
            title = (it.get("name") or "").strip()
            if title:
                for w in named_works:
                    if title.startswith(w["name"]) and title != w["name"]:
                        parent = w["row"]
                        break
        if not parent:
            return None
        # 只继承识别结果（海报/简介/评分/TMDB id），名字与分类保留本行的。
        return {"tmdb_id": parent.get("tmdb_id"),
                "media_type": "",
                "name": it.get("name") or parent.get("name"),
                "year": it.get("year") or parent.get("year"),
                "poster_url": parent.get("poster_url"),
                "overview": parent.get("overview"),
                "rating": parent.get("rating"),
                "genres": [], "keywords": []}

    ok = fail = 0
    missed: List[Dict[str, Any]] = []
    # 同作品只刮一次：key = 标题+年份+分类
    scraped: Dict[str, Optional[Dict[str, Any]]] = {}
    for it in todo:
        tkey = "|".join([(it.get("name") or "").strip().lower(),
                         str(it.get("year") or ""),
                         it.get("category") or ""])
        reused = False
        if tkey in scraped:
            t = scraped[tkey]
        else:
            t = await tmdb_service.scrape(it.get("name") or "", it.get("year"),
                                          it.get("category"))
            if not t:
                t = inherit_parent(it)
                reused = bool(t)
            scraped[tkey] = t
        if t:
            if reused:
                MediaModel.update(it["id"], poster_url=t.get("poster_url") or None,
                                  overview=t.get("overview") or None,
                                  rating=t.get("rating"), tmdb_id=t.get("tmdb_id") or None,
                                  identify_source="tmdb")
            else:
                cat = category_rules.classify_by_genres(t.get("genres") or [],
                                                        t.get("media_type") or "movie",
                                                        t.get("name") or it.get("name") or "",
                                                        t.get("keywords") or [])
                if not (t.get("genres") or []):
                    cat = t.get("media_type") or it.get("category")
                MediaModel.update(it["id"], name=t["name"], year=t.get("year"),
                                  category=cat,
                                  poster_url=t.get("poster_url") or None, overview=t.get("overview") or None,
                                  rating=t.get("rating"), tmdb_id=t.get("tmdb_id") or None,
                                  original_name=t.get("original_name") or None,
                                  identify_source="tmdb")
                _save_tmdb_meta(t)
            ok += 1
        else:
            fail += 1
            missed.append({"id": it["id"], "name": it.get("name") or "",
                           "category": it.get("category") or "",
                           "year": it.get("year")})
    return {"success": True, "data": {"ok": ok, "fail": fail, "total": len(todo),
                                      "remaining": remaining, "missed": missed}}


# ============ 媒体库 ============

@app.get("/api/media/list")
async def media_list(category: Optional[str] = None, keyword: Optional[str] = None,
                     limit: int = 500, offset: int = 0,
                     provider: Optional[str] = None):
    items = MediaModel.list_all(category=category, keyword=keyword, limit=limit,
                                offset=offset, provider=provider or None)
    # 统计口径：按「作品」算（一部剧不论多少集都算 1），不是按入库行数（一行=一集）。
    counts = {c: MediaModel.count_works(category=c) for c in category_rules.ALL_CATEGORIES}
    counts["all"] = MediaModel.count_works()
    episodes = {c: MediaModel.count_episodes(category=c) for c in category_rules.ALL_CATEGORIES}
    episodes["all"] = MediaModel.count_episodes()
    return {
        "success": True,
        "data": {
            "items": items,
            "total": MediaModel.count(category=category),
            "counts": counts,
            "episodes": episodes,
            # 兼容旧前端字段
            "movie": counts["movie"],
            "tv": counts["tv"],
        },
    }


@app.get("/api/media/works")
async def media_works(category: Optional[str] = None, keyword: Optional[str] = None,
                      sort: str = "name", limit: int = 100000, offset: int = 0,
                      provider: Optional[str] = None):
    """海报墙列表：每部作品只返回一条代表行（瘦身，首屏秒开）。

    详情弹窗的分集/多源通过 /api/media/work?work_key= 懒取。
    sort: name / rating / newest / hottest。
    """
    items = MediaModel.list_works(category=category, keyword=keyword, sort=sort,
                                  limit=limit, offset=offset, provider=provider or None)
    counts = {c: MediaModel.count_works(category=c) for c in category_rules.ALL_CATEGORIES}
    counts["all"] = MediaModel.count_works()
    episodes = {c: MediaModel.count_episodes(category=c) for c in category_rules.ALL_CATEGORIES}
    episodes["all"] = MediaModel.count_episodes()
    return {
        "success": True,
        "data": {
            "items": items,
            "total": MediaModel.count_works(category=category),
            "counts": counts,
            "episodes": episodes,
            "movie": counts["movie"],
            "tv": counts["tv"],
        },
    }


@app.get("/api/media/suggest")
async def media_suggest(q: str = "", category: Optional[str] = None, limit: int = 8):
    """搜索无结果时的相近作品推荐。

    覆盖三类输入偏差：
      1. 同音错字（凡人 → 烦人、练气 → 炼气）：这两个是不同的字，
         但 rest 部分一致，difflib 序列相似度能到 0.8；
      2. 文字顺序搞错（人凡修仙传）：用「排序后字符串相似」+ 字符集合重合率；
      3. 少量错字/少字（斗破苍穷）：difflib 原序相似度直接命中。
    不用第三方拼音库：同音不同字在 SequenceMatcher 下已经能拿到高分，
    加拼音只会引入安装依赖和常见字表维护成本。
    """
    import difflib

    q = (q or "").strip()

    def _norm(s: str) -> str:
        # 统一小写，只保留汉字/字母/数字（去掉空格、标点、季集号等干扰）
        return "".join(ch for ch in (s or "").lower() if ch.isalnum())

    target = _norm(q)
    # 单字查询命中面太宽，不做相近推荐（子串查询本身已能覆盖）
    if len(target) < 2:
        return {"success": True, "data": {"items": []}}

    rows = MediaModel.list_distinct_names(category=category)

    tset = set(target)
    t_sorted = "".join(sorted(target))

    def _score(name: str) -> float:
        n = _norm(name)
        if not n:
            return 0.0
        if target in n or n in target:
            return 0.99
        seq = difflib.SequenceMatcher(None, target, n).ratio()
        rev = difflib.SequenceMatcher(
            None, t_sorted, "".join(sorted(n))).ratio()
        jaccard = len(tset & set(n)) / (len(tset | set(n)) or 1)
        return max(seq, rev * 0.98, jaccard * 0.9)

    scored = []
    for d in rows:
        sc = _score(d.get("name") or "")
        if sc >= 0.5:
            scored.append((sc, d))
    scored.sort(key=lambda x: (-x[0], -(x[1].get("max_id") or 0)))
    items = [{**d, "score": round(sc, 3)}
             for sc, d in scored[:max(1, min(limit, 20))]]
    return {"success": True, "data": {"items": items}}


@app.get("/api/media/work")
async def media_by_work(work_key: str):
    """按作品聚合键取该作品全部媒体行（播放历史点封面拉分集列表用）。"""
    try:
        items = MediaModel.list_by_work_key(work_key)
        return {"success": True, "data": {"items": items}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/media/scan")
async def media_scan(request: dict = None):
    """扫描入库：从分享链接记录（有 STRM 或有效分享的）正则快扫入媒体库。"""
    statuses = (request or {}).get("statuses") or ["completed", "shared"]
    added = updated = 0
    for st in statuses:
        for link in ShareLinkModel.list_all(status=st, limit=10000):
            fname = link.get("file_name")
            if not fname:
                continue
            info = regex_parse_safe(fname)
            strm_path = link.get("strm_path")
            # 识别不出标题 → 用原始文件名兜底，避免入库一条空名记录
            name = (info.get("title") or "").strip() or fname.rsplit(".", 1)[0].strip() or fname
            MediaModel.upsert(
                name=name, category=info["category"], year=info.get("year"),
                season=info.get("season"), episode=info.get("episode"),
                source_link_id=link["id"], source_name=fname,
                strm_path=strm_path,
                strm_name=_Path(strm_path).name if strm_path else None,
                file_size=link.get("file_size"),
                identify_source="regex",
            )
            added += 1
    counts = {c: MediaModel.count(category=c) for c in category_rules.ALL_CATEGORIES}
    return {"success": True, "data": {"processed": added, "counts": counts,
                                      "movie": counts["movie"], "tv": counts["tv"]}}


def regex_parse_safe(name: str):
    from ai_service import regex_parse
    return regex_parse(name)


@app.post("/api/media/{media_id}/play-source")
async def media_set_play_source(media_id: int, request: PlaySourceRequest):
    """给单个媒体条目设置播放来源；传 null/空串 = 跟随全局。"""
    item = MediaModel.get(media_id)
    if not item:
        raise HTTPException(status_code=404, detail="条目不存在")
    raw = (request.source or "").strip().lower()
    if raw and raw not in ("auto", "original", "mine"):
        raise HTTPException(status_code=400, detail="播放来源必须是 auto / original / mine")
    MediaModel.update(media_id, play_source=raw)
    from play_service import get_play_source
    effective = raw if raw and raw != "auto" else get_play_source()
    return {"success": True, "data": {"media_id": media_id, "play_source": raw,
                                      "effective": effective,
                                      "message": "已跟随全局" if not raw else "已设为 " + raw}}


@app.delete("/api/media/{media_id}")
async def media_delete(media_id: int):
    MediaModel.delete(media_id)
    return {"success": True, "data": {"message": "已移出媒体库"}}


# ============ 本地临时文件清理 ============

class CleanupSettingsRequest(BaseModel):
    enabled: Optional[bool] = None
    interval: Optional[int] = None            # 秒
    upload_keep_hours: Optional[int] = None
    log_max_mb: Optional[int] = None
    cloud_tmp: Optional[bool] = None          # 是否清理 115 网盘暂存区


def _cleanup_client():
    """取当前 115 客户端（未登录返回 None，清理服务会自行降级）。"""
    try:
        return task_service.client
    except Exception:
        return None


@app.get("/api/cleanup/info")
async def cleanup_info():
    """临时目录占用现状（uploads / 孤儿 STRM / 日志 / 115 网盘暂存区）。"""
    import storage_cleanup_service
    try:
        import asyncio as _aio
        # 网盘扫描是网络 IO，放线程池
        data = await _aio.to_thread(storage_cleanup_service.info, _cleanup_client())
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("读取清理统计失败")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cleanup/run")
async def cleanup_run(dry_run: bool = False):
    """执行一次清理。dry_run=true 只统计不删除。"""
    import storage_cleanup_service
    try:
        import asyncio as _aio
        # 文件删除 / 网盘调用都是阻塞 IO，放到线程池避免卡事件循环
        r = await _aio.to_thread(storage_cleanup_service.run, dry_run, _cleanup_client())
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("临时文件清理失败")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cleanup/settings")
async def cleanup_settings(request: CleanupSettingsRequest):
    """保存清理开关与参数。"""
    if request.enabled is not None:
        SettingsModel.set("cleanup_enabled", "1" if request.enabled else "0")
    if request.interval is not None:
        SettingsModel.set("cleanup_interval", str(max(3600, int(request.interval))))
    if request.upload_keep_hours is not None:
        SettingsModel.set("cleanup_upload_keep_hours",
                          str(max(1, min(24 * 30, int(request.upload_keep_hours)))))
    if request.log_max_mb is not None:
        SettingsModel.set("cleanup_log_max_mb",
                          str(max(1, min(1024, int(request.log_max_mb)))))
    if request.cloud_tmp is not None:
        SettingsModel.set("cleanup_cloud_tmp", "1" if request.cloud_tmp else "0")
    import storage_cleanup_service
    import asyncio as _aio
    info = await _aio.to_thread(storage_cleanup_service.info, _cleanup_client())
    return {"success": True, "data": {"message": "已保存", "info": info}}


# ============ 播放直链缓存 ============

class PlayCacheRequest(BaseModel):
    enabled: Optional[bool] = None
    clear: Optional[bool] = None


@app.get("/api/play/cache")
async def get_play_cache():
    """直链缓存现状：命中/合并次数、条目数（多人同播防风控的效果指标）。"""
    from play_service import cache_info
    return {"success": True, "data": cache_info()}


@app.post("/api/play/cache")
async def set_play_cache(request: PlayCacheRequest):
    """开关直链缓存 / 清空缓存。"""
    from play_service import _cache_clear
    if request.enabled is not None:
        SettingsModel.set("play_cache_enabled", "1" if request.enabled else "0")
    if request.clear:
        _cache_clear()
    return {"success": True, "data": {"message": "已保存"}}


@app.post("/api/media/{media_id}/identify")
async def media_identify(media_id: int):
    """对单个媒体条目跑 AI 重识别 + TMDB 刮削并改名 STRM。"""
    item = MediaModel.get(media_id)
    if not item:
        raise HTTPException(status_code=404, detail="条目不存在")
    source = item.get("source_name") or item.get("name")
    info = (await ai_service.recognize_names([source]))[0]
    info = await _tmdb_enrich(info)
    old_path = item.get("strm_path")
    new_strm_path = None
    new_strm_name = item.get("strm_name")
    if old_path and _Path(old_path).exists():
        new_strm = _Path(old_path).parent / f"{_sanitize_filename(info['new_name'])}.strm"
        if new_strm != _Path(old_path):
            _Path(old_path).rename(new_strm)
        new_strm_path = str(new_strm)
        new_strm_name = new_strm.name
    tmdb = info.get("tmdb") or {}
    MediaModel.update(media_id, name=info["title"], year=info.get("year"),
                      category=info["category"], season=info.get("season"),
                      episode=info.get("episode"), strm_path=new_strm_path,
                      strm_name=new_strm_name, identify_source=info["source"],
                      poster_url=tmdb.get("poster_url") or None,
                      overview=tmdb.get("overview") or None,
                      rating=tmdb.get("rating"), tmdb_id=tmdb.get("tmdb_id") or None,
                      original_name=tmdb.get("original_name") or None)
    if item.get("source_link_id"):
        ShareLinkModel.update(item["source_link_id"], file_name=info["new_name"], strm_path=new_strm_path)
    return {"success": True, "data": {"old": item.get("name"), "new": info["new_name"],
                                      "category": info["category"], "source": info["source"]}}


# ============ WebDAV ============

@app.api_route("/dav/{path:path}", methods=[
    "OPTIONS", "PROPFIND", "GET", "HEAD", "PUT", "DELETE", "MKCOL", "MOVE", "PROPPATCH", "LOCK", "UNLOCK"])
async def dav_entry(request: Request, path: str):
    return await handle_dav(request, path)


@app.get("/api/dav/server-config")
async def dav_server_config():
    user, pwd = get_dav_credentials()
    return {
        "success": True,
        "data": {
            "user": user,
            "password": pwd,
            "enabled": dav_enabled(),
            "strm_dir": str(STRM_DIR),
            "url_hint": f"{task_service._external_base()}/dav/",
        },
    }


@app.post("/api/dav/server-config")
async def dav_server_config_save(request: dict):
    if request.get("user"):
        SettingsModel.set("dav_user", str(request["user"]).strip())
    if request.get("password"):
        SettingsModel.set("dav_pass", str(request["password"]))
    if "enabled" in request:
        SettingsModel.set("dav_enabled", "1" if request["enabled"] else "0")
    return {"success": True, "data": {"message": "WebDAV 配置已保存"}}


class DavConnRequest(BaseModel):
    name: str
    url: str
    username: str = ""
    password: str = ""


@app.get("/api/dav/connections")
async def dav_connections():
    conns = WebDAVConnectionModel.list_all()
    for c in conns:
        pwd = c.get("password") or ""
        c["password_masked"] = ("****" if pwd else "")
        c.pop("password", None)
    return {"success": True, "data": conns}


@app.post("/api/dav/connections")
async def dav_connections_create(request: DavConnRequest):
    cid = WebDAVConnectionModel.create(request.name, request.url, request.username, request.password)
    return {"success": True, "data": {"id": cid}}


@app.delete("/api/dav/connections/{conn_id}")
async def dav_connections_delete(conn_id: int):
    WebDAVConnectionModel.delete(conn_id)
    return {"success": True, "data": {"message": "已删除"}}


@app.post("/api/dav/connections/{conn_id}/test")
async def dav_connections_test(conn_id: int):
    conn = WebDAVConnectionModel.get(conn_id)
    if not conn:
        raise HTTPException(status_code=404, detail="连接不存在")
    client = WebDAVClient(conn["url"], conn.get("username") or "", conn.get("password") or "")
    return client.test()


@app.post("/api/dav/connections/{conn_id}/browse")
async def dav_connections_browse(conn_id: int, request: dict):
    conn = WebDAVConnectionModel.get(conn_id)
    if not conn:
        raise HTTPException(status_code=404, detail="连接不存在")
    path = request.get("path") or "/"
    client = WebDAVClient(conn["url"], conn.get("username") or "", conn.get("password") or "")
    try:
        return {"success": True, "data": {"path": path, "items": client.list_dir(path)}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/dav/connections/{conn_id}/download")
async def dav_connections_download(conn_id: int, path: str):
    conn = WebDAVConnectionModel.get(conn_id)
    if not conn:
        raise HTTPException(status_code=404, detail="连接不存在")
    client = WebDAVClient(conn["url"], conn.get("username") or "", conn.get("password") or "")
    try:
        upstream = client.download_stream(path)
        filename = path.rstrip("/").rsplit("/", 1)[-1] or "file"
        return StreamingResponse(
            upstream.iter_bytes(65536),
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/octet-stream"),
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


# ============ 统计接口 ============

@app.get("/api/stats")
async def get_stats():
    """获取统计信息"""
    try:
        total = ShareLinkModel.count()
        pending = ShareLinkModel.count(status="pending")
        saved = ShareLinkModel.count(status="saved")
        shared = ShareLinkModel.count(status="shared")
        completed = ShareLinkModel.count(status="completed")
        failed = ShareLinkModel.count(status="failed")

        # 媒体入库一律按「作品数」口径：一部剧不管多少集、电影多个源，都算 1。
        return {
            "success": True,
            "data": {
                "total": total,
                "pending": pending,
                "saved": saved,
                "shared": shared,
                "completed": completed,
                "failed": failed,
                "media_movie": MediaModel.count_works("movie"),
                "media_tv": MediaModel.count_works("tv"),
                "media_total": MediaModel.count_works(),
                "media_episodes": MediaModel.count_episodes(),
                "media_rows": MediaModel.count(),
                "media_counts": {c: MediaModel.count_works(c) for c in category_rules.ALL_CATEGORIES},
                "media_episode_counts": {c: MediaModel.count_episodes(c) for c in category_rules.ALL_CATEGORIES},
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 模块 C：违规分享清理 ============

@app.post("/api/cleanup/violations")
async def cleanup_violations(req: CleanupRequest):
    """扫描全部历史分享，取消违规分享（share_state=6）。

    dry_run=true 只返回待清理清单，不实际取消；dry_run=false 才真正执行。
    """
    try:
        client = get_client()
        if not client.cookies:
            raise HTTPException(status_code=400, detail="请先登录115账号")
        task_id = TaskModel.create("cleanup_violations")
        asyncio.create_task(
            cleanup_service.cleanup_violations(task_id, client, dry_run=req.dry_run,
                                               extra_states=req.extra_states)
        )
        return {"success": True, "data": {"task_id": task_id,
                "message": ("预演扫描已启动" if req.dry_run else "违规清理已启动")}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/shares/my")
async def list_my_shares(offset: int = 0, limit: int = 100):
    """列出当前账号的历史分享（实时查 115，含违规状态）。"""
    try:
        client = get_client()
        if not client.cookies:
            raise HTTPException(status_code=400, detail="请先登录115账号")
        r = client.list_my_shares(offset=offset, limit=limit)
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------- 违规分享自动监控 ----------

@app.get("/api/cleanup/monitor")
async def get_violation_monitor():
    """查询违规自动监控状态（开关、间隔、上次扫描结果、累计取消数）。"""
    return {"success": True, "data": cleanup_service.monitor_status()}


class MonitorConfigRequest(BaseModel):
    enabled: Optional[bool] = None      # 是否开启自动监控
    interval: Optional[int] = None      # 扫描间隔（秒，最小 60）
    scan_now: bool = False              # 立即扫一次
    cancel: Optional[bool] = None       # 立即扫描时是否真取消（None=按开关）
    auto_cancel: Optional[bool] = None  # 总闸：是否允许自动取消任何分享（None=不动）


@app.post("/api/cleanup/monitor")
async def set_violation_monitor(req: MonitorConfigRequest):
    """修改违规自动监控配置，或立即手动扫一次。

    auto_cancel 是「自动取消分享」总闸：关掉后，违规监控、审核未通过自动取消、
    预审探测的临时分享取消——全部只报告不执行。
    """
    try:
        if req.auto_cancel is not None:
            SettingsModel.set("auto_cancel_shares", "1" if req.auto_cancel else "0")
        if req.enabled is not None or req.interval is not None:
            cleanup_service.set_monitor_config(enabled=req.enabled, interval=req.interval)
        if req.scan_now:
            client = get_client()
            if not client.cookies:
                raise HTTPException(status_code=400, detail="请先登录115账号")
            r = await cleanup_service.run_violation_scan(client, cancel=req.cancel)
            return {"success": r.get("success", False), "data": {**r,
                    **cleanup_service.monitor_status()}}
        return {"success": True, "data": cleanup_service.monitor_status()}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------- 盘搜自动监控 ----------

@app.get("/api/pansou/config")
async def get_pansou_config():
    """查询盘搜监控配置与运行状态。"""
    try:
        return {"success": True, "data": pansou_service.get_status()}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class PansouConfigRequest(BaseModel):
    enabled: Optional[bool] = None            # 是否开启自动监控
    api_base: Optional[str] = None            # 盘搜接口地址（可填自建实例）
    auth_user: Optional[str] = None           # 自建实例开了 AUTH_ENABLED 时的用户名
    auth_pass: Optional[str] = None           # 自建实例开了 AUTH_ENABLED 时的密码
    interval: Optional[int] = None            # 扫描间隔（秒，最小 60）
    limit: Optional[int] = None               # 每关键词取多少条
    keywords: Optional[List[str]] = None      # 关键词列表
    min_year: Optional[int] = None            # 作品年份下限（0=不限）
    max_year: Optional[int] = None            # 作品年份上限（0=不限）
    name_blacklist: Optional[List[str]] = None
    name_whitelist: Optional[List[str]] = None
    formats: Optional[List[str]] = None       # 文件格式限制，空=所有视频格式
    version_strategy: Optional[str] = None    # highest_quality / lowest_size / keep_both


@app.post("/api/pansou/config")
async def set_pansou_config(req: PansouConfigRequest):
    """保存盘搜监控配置。"""
    try:
        payload = {k: v for k, v in {
            "enabled": req.enabled,
            "api_base": req.api_base,
            "auth_user": req.auth_user,
            "auth_pass": req.auth_pass,
            "interval": req.interval,
            "limit": req.limit,
            "keywords": req.keywords,
            "min_year": req.min_year,
            "max_year": req.max_year,
            "name_blacklist": req.name_blacklist,
            "name_whitelist": req.name_whitelist,
            "formats": req.formats,
            "version_strategy": req.version_strategy,
        }.items() if v is not None}
        if "version_strategy" in payload and \
                payload["version_strategy"] not in pansou_service.VERSION_STRATEGIES:
            raise HTTPException(status_code=400, detail="版本策略不合法")
        cfg = pansou_service.save_config(payload)
        return {"success": True, "data": pansou_service.get_status()}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class PansouScanRequest(BaseModel):
    dry_run: bool = False     # 预演：只列候选，不转存不入库


class PansouTestRequest(BaseModel):
    api_base: Optional[str] = None    # 不传则用已保存的地址
    auth_user: Optional[str] = None
    auth_pass: Optional[str] = None
    keyword: Optional[str] = None     # 测试用关键词，不传取已保存的第一个


@app.post("/api/pansou/test")
async def test_pansou(req: PansouTestRequest):
    """测试盘搜地址是否可用（调一次搜索，不转存不写库）。"""
    try:
        cfg = pansou_service.load_config()
        if req.api_base:
            cfg["api_base"] = req.api_base
        if req.auth_user is not None:
            cfg["auth_user"] = req.auth_user
        if req.auth_pass is not None:
            cfg["auth_pass"] = req.auth_pass
        base = pansou_service.normalize_api_base(cfg.get("api_base"))
        kw = (req.keyword or "").strip()
        if not kw:
            kws = cfg.get("keywords") or []
            kw = str(kws[0]).strip() if kws else ""
        if not kw:
            kw = "鬼吹灯"
        items = pansou_service.search(kw, api_base=base, cfg=cfg, limit=3)
        err = pansou_service.get_status().get("error") or ""
        return {"success": True, "data": {
            "api_base": base,
            "keyword": kw,
            "count": len(items),
            "sample": [{"note": i.get("note"), "url": i.get("url"),
                        "datetime": i.get("datetime")} for i in items[:3]],
            "error": err,
        }}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/pansou/scan")
async def scan_pansou(req: PansouScanRequest):
    """立即跑一轮盘搜扫描（dry_run=True 时只预演，零转存）。"""
    try:
        client = get_client()
        if not client.cookies:
            raise HTTPException(status_code=400, detail="请先登录115账号")
        r = await task_service.run_pansou_scan(dry_run=bool(req.dry_run))
        if not r.get("success"):
            raise HTTPException(status_code=409, detail=r.get("error") or "扫描未执行")
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/pansou/results")
async def get_pansou_results():
    """最近一次盘搜扫描结果明细。"""
    try:
        return {"success": True, "data": {
            "results": pansou_service.get_results(),
            "status": pansou_service.get_status(),
        }}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 磁力补集：盘搜磁力 → 115 云下载 → 分享 → 删源 → STRM ============

class MagnetFillConfigRequest(BaseModel):
    enabled: Optional[bool] = None             # 后台推进总开关
    write_enabled: Optional[bool] = None       # 写 115 总开关（默认关）
    delete_after_share: Optional[bool] = None  # 分享成功后删网盘源文件
    daily_quota: Optional[int] = None          # 每日最多新增任务数
    allow_pack: Optional[bool] = None          # 是否允许合集/整包磁力
    cid: Optional[str] = None                  # 保存目录 cid（空=自动取/建）
    extra_blacklist: Optional[List[str]] = None  # 用户追加的成人/违规词


class MagnetFillPreviewRequest(BaseModel):
    title: str                                 # 作品名（媒体库里已有）
    tmdb_id: Optional[str] = None
    season: Optional[int] = 1
    episodes: Optional[List[int]] = None       # 只预演指定集；不传=全部缺集


class MagnetFillRunRequest(BaseModel):
    title: str
    tmdb_id: Optional[str] = None
    season: Optional[int] = 1
    year: Optional[int] = 0
    category: Optional[str] = ""
    items: List[Dict[str, Any]]                # [{info_hash, episode, magnet, note, source}]
    confirm: bool = False                      # 必须 true 才真的写


@app.get("/api/magnet-fill/config")
async def get_magnet_fill_config():
    try:
        import magnet_fill_service
        return {"success": True, "data": {
            "config": magnet_fill_service.load_config(),
            "quota": magnet_fill_service.quota_info(),
        }}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/magnet-fill/config")
async def set_magnet_fill_config(req: MagnetFillConfigRequest):
    try:
        import magnet_fill_service
        payload = {k: v for k, v in req.model_dump().items() if v is not None}
        cfg = magnet_fill_service.save_config(payload)
        return {"success": True, "data": {
            "config": cfg, "quota": magnet_fill_service.quota_info()}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/magnet-fill/quota")
async def get_magnet_fill_quota():
    try:
        import magnet_fill_service
        return {"success": True, "data": magnet_fill_service.quota_info()}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/magnet-fill/preview")
async def preview_magnet_fill(req: MagnetFillPreviewRequest):
    """预演：缺集 + 磁力候选 + 内容门结论。零写入、零 115 请求。"""
    try:
        import magnet_fill_service
        r = await asyncio.to_thread(
            magnet_fill_service.preview, req.title, req.tmdb_id or "",
            int(req.season or 1), req.episodes)
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/magnet-fill/run")
async def run_magnet_fill(req: MagnetFillRunRequest):
    """提交勾选的候选。write_enabled 未开或 confirm!=true 一律 403。"""
    try:
        import magnet_fill_service
        cfg = magnet_fill_service.load_config()
        if not cfg.get("write_enabled"):
            raise HTTPException(status_code=403,
                                detail="写 115 开关未开启（write_enabled），拒绝提交")
        if not req.confirm:
            raise HTTPException(status_code=403, detail="缺少 confirm=true，拒绝提交")
        r = magnet_fill_service.submit(
            [dict(x) for x in req.items], req.title, req.tmdb_id or "",
            int(req.season or 1), int(req.year or 0), req.category or "")
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/magnet-fill/tasks")
async def list_magnet_fill_tasks(limit: int = 200):
    try:
        import magnet_fill_service
        return {"success": True, "data": {
            "tasks": magnet_fill_service.list_tasks(limit=limit),
            "quota": magnet_fill_service.quota_info(),
        }}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/magnet-fill/tasks/{task_id}/retry")
async def retry_magnet_fill_task(task_id: int):
    try:
        import magnet_fill_service
        r = magnet_fill_service.retry(task_id)
        if not r.get("ok"):
            raise HTTPException(status_code=409, detail=r.get("error") or "重试失败")
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/magnet-fill/tasks/{task_id}/cancel")
async def cancel_magnet_fill_task(task_id: int):
    try:
        import magnet_fill_service
        r = magnet_fill_service.cancel(task_id)
        if not r.get("ok"):
            raise HTTPException(status_code=409, detail=r.get("error") or "取消失败")
        return {"success": True, "data": r}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/magnet-fill/tasks/{task_id}")
async def delete_magnet_fill_task(task_id: int):
    try:
        import magnet_fill_service
        if not magnet_fill_service.MagnetFillModel.get(task_id):
            raise HTTPException(status_code=404, detail="任务不存在")
        magnet_fill_service.MagnetFillModel.delete(task_id)
        return {"success": True, "data": {"deleted": task_id}}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 模块 B：媒体库整理分享 ============

@app.get("/api/library/config")
async def get_library_config():
    """整理分享模块的配置（源目录 / 视频根目录 cid / 预演开关 / 删源开关），刷新不丢"""
    return {"success": True, "data": {
        "sources": SettingsModel.get("lib_sources", "") or "",
        "library_cid": SettingsModel.get("lib_library_cid", "") or "",
        "dry_run": SettingsModel.get("lib_dry_run", "0") == "1",
        "delete_after": SettingsModel.get("lib_delete_after", "") == "1",
        "dir_template": SettingsModel.get("lib_dir_template", "") or library_service.DEFAULT_DIR_TEMPLATE,
        "episode_template": SettingsModel.get("lib_episode_template", "") or library_service.DEFAULT_EPISODE_TEMPLATE,
        "movie_template": SettingsModel.get("lib_movie_template", "") or library_service.DEFAULT_MOVIE_TEMPLATE,
        "template_vars": library_service._TEMPLATE_VARS,
    }}


@app.post("/api/library/config")
async def set_library_config(req: LibraryConfigRequest):
    if req.sources is not None:
        SettingsModel.set("lib_sources", req.sources)
    if req.library_cid is not None:
        SettingsModel.set("lib_library_cid", req.library_cid.strip())
    if req.dry_run is not None:
        SettingsModel.set("lib_dry_run", "1" if req.dry_run else "0")
    if req.delete_after is not None:
        SettingsModel.set("lib_delete_after", "1" if req.delete_after else "0")
    if req.dir_template is not None:
        SettingsModel.set("lib_dir_template", req.dir_template.strip())
    if req.episode_template is not None:
        SettingsModel.set("lib_episode_template", req.episode_template.strip())
    if req.movie_template is not None:
        SettingsModel.set("lib_movie_template", req.movie_template.strip())
    return {"success": True, "data": {"message": "已保存"}}


async def _run_library_organize(task_id: int, client, source_cids, library_cid,
                                dry_run: bool, delete_after: bool):
    """跑整理流程并兜底异常——不让任务永远卡在 running。"""
    try:
        await library_service.organize_and_share(
            task_id, client, source_cids, library_cid,
            dry_run=dry_run, delete_after=delete_after)
    except Exception as e:
        logger.exception("媒体库整理异常: %s", e)
        TaskModel.update(task_id, status="failed", message=f"整理失败: {e}")


@app.post("/api/library/organize")
async def library_organize(req: LibraryOrganizeRequest):
    """扫描源目录视频 → TMDB 识别 → 按作品整理 → 生成永久分享 → 删除作品文件夹。

    dry_run=true 只扫描识别并返回整理/分享计划，不实际移动/分享/删除。
    """
    try:
        client = get_client()
        if not client.cookies:
            raise HTTPException(status_code=400, detail="请先登录115账号")
        # 解析源目录与根目录（支持 cid 或绝对路径）
        source_cids = [library_service.resolve_cid(client, s.strip()) for s in req.sources if s.strip()]
        library_cid = library_service.resolve_cid(client, req.library_cid.strip())
        # 是否删源：请求显式指定优先，否则跟随全局「保留网盘源文件」设置
        delete_after = task_service._cleanup_after_share() if req.delete_after is None else req.delete_after
        task_id = TaskModel.create("library_organize")
        asyncio.create_task(
            _run_library_organize(task_id, client, source_cids, library_cid,
                                   dry_run=req.dry_run, delete_after=delete_after)
        )
        return {"success": True, "data": {"task_id": task_id,
                "message": ("预演扫描已启动" if req.dry_run else "媒体库整理已启动"),
                "source_cids": source_cids, "library_cid": library_cid,
                "delete_after": delete_after}}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=APP_HOST, port=APP_PORT, reload=APP_DEBUG)
