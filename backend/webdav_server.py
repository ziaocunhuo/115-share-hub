"""
WebDAV 服务端 —— 把 STRM / 媒体库通过 WebDAV 暴露出去。

其它设备（Emby / Jellyfin / Infuse / 文件管理器 / rclone）可直接挂载：
    http://<host>:<port>/dav/

目录为**虚拟树**（实时由 media_items 表生成，不落真实目录）：
    /dav/电影/Title (Year).strm
    /dav/剧集/Title (Year)/Title (Year) S01E01.strm
    /dav/未分类/xxx.strm                        <- 尚未入库/未识别的 STRM
旧路径 /dav/strm/... 仍然兼容（等价于根目录）。
GET 一个 .strm 时返回文件内容（302 播放地址），播放器即可直接播放。

凭据存 settings 表：dav_user / dav_pass；未配置时默认 115hub / 115hub。
开关存 settings 表：dav_enabled（"1" 开 / "0" 关，默认开）。
"""
import re
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from fastapi import Request, Response
from fastapi.responses import FileResponse

from database import SettingsModel, MediaModel
from config import STRM_DIR


def get_dav_credentials() -> Tuple[str, str]:
    return (
        SettingsModel.get("dav_user", "115hub") or "115hub",
        SettingsModel.get("dav_pass", "115hub") or "115hub",
    )


def dav_enabled() -> bool:
    return SettingsModel.get("dav_enabled", "1") != "0"


def _check_auth(request: Request) -> bool:
    import base64
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Basic "):
        return False
    try:
        user, _, pwd = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
    except Exception:
        return False
    expect_user, expect_pass = get_dav_credentials()
    return user == expect_user and pwd == expect_pass


_401 = Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="115hub"'})


def _now_http() -> str:
    return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


def _prop_item(href: str, is_dir: bool, size: int = 0, display: str = "") -> str:
    display = escape(display or unquote(href.rstrip("/").rsplit("/", 1)[-1]) or "/")
    res = (
        f'<D:resourcetype><D:collection/></D:resourcetype>' if is_dir
        else f'<D:resourcetype/><D:getcontentlength>{size}</D:getcontentlength>'
    )
    return (
        f"<D:response>"
        f"<D:href>{escape(href)}</D:href>"
        f"<D:propstat><D:prop>"
        f"<D:displayname>{display}</D:displayname>"
        f"{res}"
        f"<D:getlastmodified>{_now_http()}</D:getlastmodified>"
        f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
        f"</D:response>"
    )


def _multistatus(items: List[str]) -> Response:
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<D:multistatus xmlns:D="DAV:">' + "".join(items) + "</D:multistatus>"
    )
    return Response(content=body, status_code=207, media_type="application/xml; charset=utf-8")


def _virtual_children(sub: str) -> List[Tuple[str, bool, int, Optional[Dict[str, Any]]]]:
    """列出虚拟树的子项。sub 形如 ''（根）或 '电影' 或 '剧集/剧名 (年份)'。

    返回 [(name, is_dir, size, media_item_or_None), ...]
    （调用方已把旧路径前缀 strm/ 归一化掉）
    """
    parts = [p for p in sub.split("/") if p]
    out: List[Tuple[str, bool, int, Optional[Dict[str, Any]]]] = []

    if not parts:  # 根：直接展示所有分类
        for cat in ("电影", "剧集", "未分类"):
            out.append((cat, True, 0, None))
        return out

    category = unquote(parts[0])
    if category not in ("电影", "剧集", "未分类"):
        return out

    items = MediaModel.list_all()
    if len(parts) == 1:  # /<分类>/
        seen_dirs = set()
        for it in items:
            if it.get("category") == ("movie" if category == "电影" else "tv" if category == "剧集" else None):
                if category == "剧集":
                    d = f"{it['name']} ({it.get('year') or 'Unknown'})"
                    seen_dirs.add(d)
                else:
                    seen_dirs.add(it["name"])
        if category == "未分类":
            # 未分类：扫描 STRM 目录里不在库中的文件
            try:
                known = {it.get("strm_path") for it in items}
                for p in STRM_DIR.glob("*.strm"):
                    if str(p) not in known:
                        out.append((p.name, False, p.stat().st_size, None))
            except OSError:
                pass
        else:
            for d in sorted(seen_dirs):
                out.append((d, True, 0, None))
        return out

    # /<分类>/<剧名 (年份)/  或 /<分类>/<片名>/
    if len(parts) == 2:
        title = unquote(parts[1])
        m = re.match(r"(.*)\s*\((\d{4}|Unknown)\)$", title)
        base_name = (m.group(1) if m else title).strip()
        want_cat = "tv" if category == "剧集" else "movie"
        for it in items:
            if it.get("category") == want_cat and it.get("name") == base_name:
                name = it.get("strm_name") or (Path(it["strm_path"]).name if it.get("strm_path") else f"{it['name']}.strm")
                out.append((name, False, it.get("file_size") or 0, it))
        return out

    return out


def _find_strm_file(sub: str) -> Optional[Path]:
    """把虚拟路径映射回真实 strm 文件。（sub 已归一化，无 strm/ 前缀）"""
    parts = [p for p in sub.split("/") if p]
    if not parts:
        return None
    fname = unquote(parts[-1])
    if not fname.lower().endswith(".strm"):
        return None
    # 未分类：直接是真实文件名
    if len(parts) == 2 and unquote(parts[0]) == "未分类":
        p = STRM_DIR / fname
        return p if p.exists() else None
    # 库内：按 strm_name 反查
    for it in MediaModel.list_all():
        cand = it.get("strm_name") or (Path(it["strm_path"]).name if it.get("strm_path") else "")
        if cand == fname and it.get("strm_path") and Path(it["strm_path"]).exists():
            return Path(it["strm_path"])
    # 兜底：全局按文件名找
    p = STRM_DIR / fname
    return p if p.exists() else None


async def handle_dav(request: Request, sub_path: str) -> Response:
    """统一入口（在 main.py 挂 /dav/{path:path}）。"""
    method = request.method.upper()
    if method == "OPTIONS":
        return Response(status_code=200, headers={
            "Allow": "OPTIONS, GET, HEAD, PUT, DELETE, PROPFIND, MKCOL, MOVE",
            "DAV": "1",
        })
    if not dav_enabled():
        return Response(status_code=403, content="WebDAV 服务已关闭（设置 → WebDAV 服务 可开启）")
    if not _check_auth(request):
        return _401

    sub = (sub_path or "").strip("/")
    # 兼容旧路径 /dav/strm/...：去掉 strm 中间层
    if sub == "strm" or sub.startswith("strm/"):
        sub = sub[len("strm"):].strip("/")

    if method in ("PROPFIND", "HEAD", "GET"):
        if method == "PROPFIND":
            depth = request.headers.get("Depth", "1")
            self_href = "/dav/" + sub + ("/" if sub else "")
            items = [_prop_item(self_href, True)]
            if depth != "0":
                for name, is_dir, size, _it in _virtual_children(sub):
                    child_href = "/dav/" + (sub + "/" if sub else "") + quote(name) + ("/" if is_dir else "")
                    items.append(_prop_item(child_href, is_dir, size))
            return _multistatus(items)

        # GET / HEAD：返回 strm 文件内容
        f = _find_strm_file(sub)
        if f is None:
            # 可能是目录 GET，给个说明
            if not sub.rsplit("/", 1)[-1].lower().endswith(".strm"):
                return Response("115hub WebDAV (strm tree)\n", media_type="text/plain")
            return Response(status_code=404)
        return FileResponse(f, media_type="text/plain", filename=f.name)

    if method == "DELETE":
        f = _find_strm_file(sub)
        if f and f.exists():
            f.unlink()
            return Response(status_code=204)
        return Response(status_code=404)

    # 其余方法（PUT/MKCOL/MOVE）在虚拟树上不落地，返回禁止
    return Response(status_code=403, content="只读 WebDAV（STRM 虚拟树）")
