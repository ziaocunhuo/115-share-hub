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
from pydantic import BaseModel
from pathlib import Path as _Path

from config import APP_HOST, APP_PORT, APP_DEBUG, UPLOAD_DIR, STRM_DIR
from database import (init_db, ShareLinkModel, TaskModel, SettingsModel,
                      MediaModel, WebDAVConnectionModel)
from p115_client import P115Client, extract_115_links_from_text
from task_service import task_service
from play_service import resolve_play_url
import ai_service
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

# 使用绝对路径，确保从任何目录启动都能找到文件
BASE_DIR = Path(__file__).parent.parent
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "frontend" / "static")), name="static")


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


@app.on_event("shutdown")
async def shutdown_event():
    task_service.stop_monitoring()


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

        return {
            "success": True,
            "data": {"message": "登录成功"}
        }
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

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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
    return {"success": True, "data": {"message": "已保存，点「重新生成全部」让存量 STRM 按新模式重写"}}


@app.post("/api/strm/sync")
async def sync_strm():
    """手动触发 STRM 巡检：本地 STRM 与 115 媒体库比对，缺失的自动补传。

    后台也会定时跑（STRM_SYNC_INTERVAL，默认 10 分钟），这个接口是给
    用户「刚整理完想立刻补齐」用的。
    """
    import asyncio as _asyncio
    try:
        result = await _asyncio.to_thread(task_service.sync_strm_to_115)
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
    try:
        if (SettingsModel.get("strm_mode") or "").strip() == "redirect":
            task_service._generate_strm(link_id, "", link.get("file_name") or f"video_{link_id}")
        elif pickcode:
            task_service._generate_strm(link_id, pickcode, link.get("file_name") or f"video_{link_id}")
        else:
            raise RuntimeError("无 pickcode，无法生成直链模式 STRM")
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
            if (SettingsModel.get("strm_mode") or "").strip() == "redirect" or pickcode:
                task_service._generate_strm(lid, pickcode, link.get("file_name") or f"video_{lid}")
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
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============ 302 播放（外部播放器入口） ============

@app.get("/play/{link_id}")
@app.get("/play/{link_id}/{file_name}")
async def play_redirect(request: Request, link_id: int, file_name: str = "video.mp4"):
    """302 到真实播放直链。STRM/外部播放器直接打开这个地址即可播放。

    ⚠️ 必须把**播放器的 User-Agent** 透传给取链逻辑：
       走自有网盘直链通道时，115 的 CDN 签名绑 UA（URL 里 f=1），
       播放器用别的 UA 请求 CDN 会 403。用同一个 UA 签名即可正常播放。
    """
    try:
        from urllib.parse import unquote
        fname = unquote(file_name) if file_name else "video.mp4"
        client = task_service.client or get_client()
        ua = request.headers.get("user-agent") if request is not None else None
        result = resolve_play_url(client, link_id, fname, user_agent=ua)
        return RedirectResponse(result["url"], status_code=302)
    except LookupError:
        raise HTTPException(status_code=404, detail="记录不存在")
    except Exception as e:
        # 底层解析/网络异常统一翻译成人话，避免播放器显示一串代码
        msg = str(e)
        if "Expecting value" in msg or "JSONDecode" in msg or "json" in msg.lower() and "expect" in msg.lower():
            msg = "115 接口返回异常（可能触发风控），请稍后重试；若持续失败请到 Web 端重新登录 115"
        elif not msg or len(msg) > 200:
            msg = "取播放地址失败，请稍后重试"
        raise HTTPException(status_code=502, detail=msg)


# ============ AI 识别 / 分类改名 ============

class AIConfigRequest(BaseModel):
    api_url: str = ""
    api_key: Optional[str] = None
    model: str = ""


@app.get("/api/ai/config")
async def get_ai_config():
    cfg = ai_service.get_ai_config()
    key = cfg.get("api_key") or ""
    return {
        "success": True,
        "data": {
            "api_url": cfg.get("api_url", ""),
            "model": cfg.get("model", ""),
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
    return {"success": True, "data": {"message": "AI 配置已保存"}}


@app.post("/api/ai/test")
async def test_ai():
    return await ai_service.test_connection()


@app.get("/api/ai/models")
async def list_ai_models():
    try:
        models = await ai_service.list_models()
        return {"success": True, "data": models}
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


@app.post("/api/ai/rename-links")
async def ai_rename_links(request: dict):
    """对分享链接记录执行 AI 改名：重命名 STRM 文件 + 更新链接记录 + 同步媒体库。
    body: {"link_ids": [...], "apply_library": true}

    防超负荷：AI 识别一次批量提交（原本逐条调 = N 次请求），
    TMDB 刮削靠 tmdb_service 的缓存 + 节流控制频率。
    """
    link_ids = request.get("link_ids") or []
    if not link_ids:
        raise HTTPException(status_code=400, detail="link_ids 不能为空")
    client = task_service.client or get_client()
    results = []
    # 先取出所有待处理的文件名，一次性批量 AI 识别
    links: List[Tuple[int, Dict[str, Any], str]] = []
    for lid in link_ids:
        link = ShareLinkModel.get(lid)
        if not link:
            results.append({"link_id": lid, "success": False, "message": "记录不存在"})
            continue
        links.append((lid, link, link.get("file_name") or ""))
    infos: List[Dict[str, Any]] = []
    if links:
        try:
            infos = await ai_service.recognize_names([f[2] for f in links])
        except Exception as e:
            logger.exception("批量 AI 识别失败")
            infos = []
        if len(infos) != len(links):
            infos = list(infos) + [{} for _ in range(len(links) - len(infos))]
    for (lid, link, fname), info in zip(links, infos):
        try:
            if not info:
                info = regex_parse(fname)
            info = await _tmdb_enrich(info, scrape=request.get("scrape", True))
            new_name = info["new_name"]
            # 重命名 STRM 文件
            old_path = link.get("strm_path")
            new_strm_path = None
            if old_path and _Path(old_path).exists():
                new_strm = _Path(old_path).parent / f"{_sanitize_filename(new_name)}.strm"
                if new_strm != _Path(old_path):
                    _Path(old_path).rename(new_strm)
                new_strm_path = str(new_strm)
            ShareLinkModel.update(lid, file_name=new_name, strm_path=new_strm_path)
            # 同步媒体库（含 TMDB 刮削信息）
            if request.get("apply_library", True):
                tmdb = info.get("tmdb") or {}
                MediaModel.upsert(
                    name=info["title"], category=info["category"], year=info.get("year"),
                    season=info.get("season"), episode=info.get("episode"),
                    source_link_id=lid, source_name=fname,
                    strm_path=new_strm_path, strm_name=_Path(new_strm_path).name if new_strm_path else None,
                    identify_source=info["source"],
                )
                if tmdb:
                    mid = MediaModel.find_by_source_link(lid)
                    if mid:
                        MediaModel.update(mid["id"], poster_url=tmdb.get("poster_url") or None,
                                          overview=tmdb.get("overview") or None,
                                          rating=tmdb.get("rating"), tmdb_id=tmdb.get("tmdb_id") or None,
                                          original_name=tmdb.get("original_name") or None)
            results.append({"link_id": lid, "success": True, "old": fname, "new": new_name,
                            "category": info["category"], "source": info["source"]})
        except Exception as e:
            results.append({"link_id": lid, "success": False, "message": str(e)})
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
    if scrape and tmdb_service.tmdb_enabled():
        try:
            t = await tmdb_service.scrape(info.get("title") or "", info.get("year"), info.get("category"))
            if t:
                # 用 TMDB 的中文名替换标题（更准），年份以 TMDB 为准
                info["title"] = t["name"]
                if t.get("year"):
                    info["year"] = t["year"]
                # 六分类（电影/电视剧/综艺/动漫/动画片/纪录片）——靠 TMDB genre 判定
                genres = t.get("genres") or []
                if genres:
                    info["category"] = category_rules.classify_by_genres(
                        genres, t.get("media_type") or "movie", t["name"],
                        t.get("keywords") or [])
                elif t.get("media_type"):
                    info["category"] = t["media_type"]
                info["tmdb"] = t
                info["source"] = "tmdb"
        except Exception as e:
            logger.warning(f"TMDB enhance failed: {e}")
    return info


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
    return {"success": True, "data": t}


@app.post("/api/media/scrape-all")
async def media_scrape_all(request: dict = None):
    """批量 TMDB 刮削：优先刮没有海报的条目。body: {"limit": 50}

    body.reclassify=True 时，连已有封面的老条目也重刮（只为把 movie/tv 两分类
    重新判定成六分类），分类不变得不动，避免无谓的写库。

    防限流：
      - 同名同年的条目只刮一次（一部剧 50 集共用一份结果），其余直接套用。
      - 每次出网间隔由 tmdb_service._throttle 统一控制。
    """
    limit = int((request or {}).get("limit") or 50)
    reclassify = bool((request or {}).get("reclassify"))
    items = MediaModel.list_all(limit=2000)
    if reclassify:
        todo = [it for it in items
                if not it.get("poster_url") or it.get("category") in ("movie", "tv")][:limit]
    else:
        todo = [it for it in items if not it.get("poster_url")][:limit]
    ok = fail = 0
    # 同作品只刮一次：key = 标题+年份+分类
    scraped: Dict[str, Optional[Dict[str, Any]]] = {}
    for it in todo:
        tkey = "|".join([(it.get("name") or "").strip().lower(),
                         str(it.get("year") or ""),
                         it.get("category") or ""])
        if tkey in scraped:
            t = scraped[tkey]
        else:
            t = await tmdb_service.scrape(it.get("name") or "", it.get("year"),
                                          it.get("category"))
            scraped[tkey] = t
        if t:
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
            ok += 1
        else:
            fail += 1
    return {"success": True, "data": {"ok": ok, "fail": fail, "total": len(todo)}}


# ============ 媒体库 ============

@app.get("/api/media/list")
async def media_list(category: Optional[str] = None, keyword: Optional[str] = None,
                     limit: int = 500, offset: int = 0):
    items = MediaModel.list_all(category=category, keyword=keyword, limit=limit, offset=offset)
    counts = {c: MediaModel.count(category=c) for c in category_rules.ALL_CATEGORIES}
    counts["all"] = MediaModel.count()
    return {
        "success": True,
        "data": {
            "items": items,
            "total": MediaModel.count(category=category),
            "counts": counts,
            # 兼容旧前端字段
            "movie": counts["movie"],
            "tv": counts["tv"],
        },
    }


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


@app.delete("/api/media/{media_id}")
async def media_delete(media_id: int):
    MediaModel.delete(media_id)
    return {"success": True, "data": {"message": "已移出媒体库"}}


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

        return {
            "success": True,
            "data": {
                "total": total,
                "pending": pending,
                "saved": saved,
                "shared": shared,
                "completed": completed,
                "failed": failed,
                "media_movie": MediaModel.count("movie"),
                "media_tv": MediaModel.count("tv"),
                "media_total": MediaModel.count(),
                "media_counts": {c: MediaModel.count(c) for c in category_rules.ALL_CATEGORIES},
            }
        }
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
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=APP_HOST, port=APP_PORT, reload=APP_DEBUG)
