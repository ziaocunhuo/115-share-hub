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
import category_rules

# 中文名 → 分类键（与 category_rules.CATEGORY_LABELS 反向）。顺序即虚拟树展示顺序。
DAV_CATEGORIES = [
    ("电影", "movie"),
    ("剧集", "tv"),
    ("动漫", "anime"),
    ("纪录片", "doc"),
    ("综艺", "variety"),
    ("动画片", "cartoon"),
]
_LABEL_TO_KEY = {label: key for label, key in DAV_CATEGORIES}
# 分集型分类：在分类下再建一层「剧名 (年份)」目录
_EPISODE_LABELS = {label for label, key in DAV_CATEGORIES
                   if category_rules.is_episode_category(key)}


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


def _work_key(it: Dict[str, Any]) -> str:
    """作品聚合键：优先 tmdb_id，退化 名称+年份。同名不同年不会并到一起。"""
    tid = (it.get("tmdb_id") or "").strip()
    if tid:
        return f"t:{tid}"
    return f"n:{it.get('name') or ''}|{it.get('year') or 0}"


def _work_dir_name(it: Dict[str, Any]) -> str:
    """作品目录显示名：`标题 (年份)`；无年份则仅标题。"""
    name = it.get("name") or ""
    year = it.get("year")
    return f"{name} ({year})" if year else name


def _virtual_children(sub: str) -> List[Tuple[str, bool, int, Optional[Dict[str, Any]]]]:
    """列出虚拟树的子项。sub 形如 ''（根）/ '电影' / '剧集/剧名 (年份)'。

    树统一三层：根 → 分类 → 作品(年份) → .strm 文件。
    （调用方已把旧路径前缀 strm/ 归一化掉）
    """
    parts = [p for p in sub.split("/") if p]
    out: List[Tuple[str, bool, int, Optional[Dict[str, Any]]]] = []

    if not parts:  # 根：所有分类 + 未分类
        for label, _key in DAV_CATEGORIES:
            out.append((label, True, 0, None))
        out.append(("未分类", True, 0, None))
        return out

    category = unquote(parts[0])
    if category == "未分类":
        # 未分类：扫描 STRM 目录（含子目录）里不在库中的 .strm
        known = set()
        for it in MediaModel.list_all():
            p = it.get("strm_path")
            if p:
                known.add(str(Path(p)))
        try:
            for p in STRM_DIR.rglob("*.strm"):
                if str(p) not in known:
                    out.append((p.name, False, p.stat().st_size, None))
        except OSError:
            pass
        out.sort(key=lambda x: x[0])
        return out

    want_key = _LABEL_TO_KEY.get(category)
    if not want_key:
        return out  # 未知分类

    items = [it for it in MediaModel.list_all() if (it.get("category") or "") == want_key]

    if len(parts) == 1:  # /<分类>/ → 列作品目录
        seen = {}
        for it in items:
            wk = _work_key(it)
            if wk not in seen:
                seen[wk] = it
        for wk in sorted(seen, key=lambda k: _work_dir_name(seen[k])):
            out.append((_work_dir_name(seen[wk]), True, 0, None))
        return out

    # /<分类>/<作品 (年份) {tmdb-xxx}>/ → 列该作品的所有 strm
    if len(parts) == 2:
        title = unquote(parts[1])
        # 目录名可能是 `标题 (年份) {tmdb-xxx}`：优先抽 tmdb 标记精确反查，
        # 否则退化按「标题 + 年份」匹配。
        tm = re.search(r"\{tmdb-(\d+)\}", title)
        want_tmdb = tm.group(1) if tm else None
        base = re.sub(r"\s*\{tmdb-[^}]*\}\s*$", "", title).strip()
        m = re.match(r"(.*?)\s*\((\d{4}|Unknown)\)\s*$", base)
        base_name = (m.group(1) if m else base).strip()
        year_want = int(m.group(2)) if (m and m.group(2).isdigit()) else None
        for it in items:
            if want_tmdb:
                if str(it.get("tmdb_id") or "").strip() != want_tmdb:
                    continue
            else:
                if (it.get("name") or "").strip() != base_name:
                    continue
                if year_want is not None and (it.get("year") or 0) != year_want:
                    continue
            name = it.get("strm_name") or (
                Path(it["strm_path"]).name if it.get("strm_path") else f"{it['name']}.strm")
            out.append((name, False, it.get("file_size") or 0, it))
        out.sort(key=lambda x: x[0])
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
    # 未分类：直接是真实文件名（递归找）
    if len(parts) >= 2 and unquote(parts[0]) == "未分类":
        # 优先精确，再递归兜底
        p = STRM_DIR / fname
        if p.exists():
            return p
        for cand in STRM_DIR.rglob(fname):
            return cand
        return None
    # 库内：按 strm_name 反查（list_all 已无 500 上限）
    for it in MediaModel.list_all():
        cand = it.get("strm_name") or (
            Path(it["strm_path"]).name if it.get("strm_path") else "")
        if cand == fname and it.get("strm_path") and Path(it["strm_path"]).exists():
            return Path(it["strm_path"])
    # 兜底：递归按文件名找
    for cand in STRM_DIR.rglob(fname):
        return cand
    return None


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
