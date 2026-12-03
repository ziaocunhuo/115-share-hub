"""
临时文件清理 —— 定期清掉运行期产生的垃圾，含**本地**与**115 网盘暂存区**。

⚠️ 播放链路是「/play/{id} 302 直跳到 115 CDN」，视频流**不落本地磁盘**，
   所以不存在「播放把内存/磁盘占满」的隐患。真正会无限增长的是这四类：

   ① data/uploads/     提取链接时上传的 txt、导出的 CSV/JSON，用完不删会一直堆
   ② data/strm/        媒体删除 / 链接删除后残留的孤儿 STRM（不被任何记录引用）
   ③ data/*.log        运行日志，超过上限就截断（保留尾部，便于排查最近问题）
   ④ 115 网盘暂存区    settings.target_cid（如「自动转存集合」）：转存落点。
                       转存 → 把视频 move 进媒体库后，目录壳与已处理过的旧集
                       会留在暂存区；再次转存时 115 用 userfile_repeat=1
                       自动重命名，于是堆出 (1)(2)(3)… 的整份副本。

   ⚠️ ④ 的判定必须严格：只删「递归展开后、文件 fid 不在数据库引用集里」的条目。
      实测 183 GB 残留全部 verified 未被引用后才允许删。绝不能按名字猜。

安全铁律：
  - 只删「明确是垃圾」的文件：uploads 按修改时间超龄；STRM 必须确认
    media_items.strm_path 与 share_links.strm_path 都没有引用它；
  - 正在使用的文件一律不动（检查 mtime，默认保留 30 分钟内改过的）；
  - 日志只截断不删除，保留最后 N 行；
  - 网盘暂存区默认**关闭**（cleanup_cloud_tmp），开启后也只删未被引用的条目；
  - 每次清理都返回明细，前端可直接展示「删了什么、省了多少」。
"""
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import DATA_DIR, STRM_DIR, UPLOAD_DIR
from database import MediaModel, SettingsModel

logger = logging.getLogger(__name__)

# ---- 默认参数（都可被 settings 覆盖） ----
DEFAULT_UPLOAD_KEEP_HOURS = 24          # uploads 里超过 24 小时的文件可删
DEFAULT_LOG_MAX_MB = 10                 # 单个 .log 超过 10MB 就截断
DEFAULT_LOG_KEEP_LINES = 2000           # 截断后保留最后 2000 行
DEFAULT_CLEANUP_INTERVAL = 6 * 3600     # 后台每 6 小时扫一次
MIN_ACTIVE_AGE_SECONDS = 1800           # 30 分钟内改过的文件一律不动

LOG_FILES = ("task_service.log",)

# 网盘暂存区（settings.target_cid）单轮最多删多少条顶层条目，防一次性打爆 115 接口
CLOUD_TMP_MAX_PER_RUN = 200


# ---------- 配置读写 ----------

def cleanup_enabled() -> bool:
    return SettingsModel.get("cleanup_enabled", "1") != "0"


def cleanup_interval() -> int:
    try:
        v = int(SettingsModel.get("cleanup_interval", "") or DEFAULT_CLEANUP_INTERVAL)
    except Exception:
        v = DEFAULT_CLEANUP_INTERVAL
    return max(3600, v)


def upload_keep_hours() -> int:
    try:
        v = int(SettingsModel.get("cleanup_upload_keep_hours", "") or DEFAULT_UPLOAD_KEEP_HOURS)
    except Exception:
        v = DEFAULT_UPLOAD_KEEP_HOURS
    return max(1, v)


def log_max_mb() -> int:
    try:
        v = int(SettingsModel.get("cleanup_log_max_mb", "") or DEFAULT_LOG_MAX_MB)
    except Exception:
        v = DEFAULT_LOG_MAX_MB
    return max(1, v)


def cloud_tmp_enabled() -> bool:
    """网盘暂存区清理开关（settings.cleanup_cloud_tmp，默认关）。

    默认关是刻意的：它会真的删 115 网盘里的文件，属于不可逆操作，
    必须由用户在面板上显式打开（或手动点一次清理）才执行。
    """
    return (SettingsModel.get("cleanup_cloud_tmp", "0") or "0").strip() == "1"


def _target_cid() -> str:
    return (SettingsModel.get("target_cid") or "").strip()


# ---------- 统计 ----------

def _dir_usage(p: Path) -> Dict[str, Any]:
    """统计目录占用：文件数、总字节、最老/最新修改时间。"""
    files = 0
    size = 0
    oldest: Optional[float] = None
    newest: Optional[float] = None
    try:
        for f in p.iterdir():
            if not f.is_file():
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            files += 1
            size += st.st_size
            mt = st.st_mtime
            oldest = mt if oldest is None else min(oldest, mt)
            newest = mt if newest is None else max(newest, mt)
    except OSError:
        pass
    return {
        "files": files,
        "bytes": size,
        "oldest": _fmt_ts(oldest),
        "newest": _fmt_ts(newest),
    }


def _fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _log_usage() -> Dict[str, Any]:
    files = 0
    size = 0
    biggest = ""
    biggest_size = 0
    for name in LOG_FILES:
        p = DATA_DIR / name
        try:
            if not p.is_file():
                continue
            st = p.stat()
        except OSError:
            continue
        files += 1
        size += st.st_size
        if st.st_size > biggest_size:
            biggest_size = st.st_size
            biggest = name
    return {"files": files, "bytes": size, "biggest": biggest,
            "biggest_bytes": biggest_size}


def info(client=None) -> Dict[str, Any]:
    """清理面板用的现状统计。client 传了才顺带统计网盘暂存区。"""
    up = _dir_usage(UPLOAD_DIR)
    st = _dir_usage(STRM_DIR)
    orphan = _count_orphan_strm()
    cloud = cloud_tmp_info(client) if client is not None else {
        "enabled": cloud_tmp_enabled(), "cid": _target_cid(),
        "entries": 0, "files": 0, "bytes": 0, "items": [], "error": ""}
    return {
        "enabled": cleanup_enabled(),
        "interval": cleanup_interval(),
        "upload_keep_hours": upload_keep_hours(),
        "log_max_mb": log_max_mb(),
        "uploads": up,
        "strm": {**st, "orphan": orphan["count"], "orphan_bytes": orphan["bytes"]},
        "logs": _log_usage(),
        "cloud_tmp": cloud,
        "total_bytes": up["bytes"] + orphan["bytes"] + int(cloud.get("bytes") or 0),
        "strm_dir": str(STRM_DIR),
        "upload_dir": str(UPLOAD_DIR),
    }


# ---------- STRM 孤儿判定 ----------

def _referenced_strm_paths() -> set:
    """所有被记录引用的 STRM 绝对路径（媒体库 + 链接表）。"""
    from database import ShareLinkModel
    refs = set()

    def _add(v):
        if not v:
            return
        try:
            refs.add(str(Path(str(v)).resolve()).lower())
        except Exception:
            refs.add(str(v).lower())

    try:
        # 默认 limit=500，这里要全量（库里条目数可能超过 500）
        for it in MediaModel.list_all(limit=100000):
            _add(it.get("strm_path"))
            # 有的条目 strm_path 为空但记录了 strm_name，按 STRM_DIR/名字 也算引用
            sn = (it.get("strm_name") or "").strip()
            if sn and not it.get("strm_path"):
                _add(str(STRM_DIR / sn))
    except Exception:
        logger.exception("读取媒体库 strm_path 失败")
    try:
        for row in ShareLinkModel.list_all(limit=100000):
            _add(row.get("strm_path"))
    except Exception:
        logger.exception("读取链接表 strm_path 失败")
    return refs


def _count_orphan_strm() -> Dict[str, int]:
    refs = _referenced_strm_paths()
    count = 0
    size = 0
    try:
        for f in STRM_DIR.glob("*.strm"):
            if str(f.resolve()).lower() in refs:
                continue
            try:
                size += f.stat().st_size
            except OSError:
                pass
            count += 1
    except OSError:
        pass
    return {"count": count, "bytes": size}


# ---------- 清理执行 ----------

def _clean_uploads(keep_hours: int, dry_run: bool) -> Dict[str, Any]:
    cutoff = time.time() - keep_hours * 3600
    deleted: List[str] = []
    freed = 0
    skipped = 0
    try:
        for f in UPLOAD_DIR.iterdir():
            if not f.is_file():
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            if st.st_mtime > cutoff or (time.time() - st.st_mtime) < MIN_ACTIVE_AGE_SECONDS:
                skipped += 1
                continue
            if dry_run:
                deleted.append(f.name)
                freed += st.st_size
                continue
            try:
                f.unlink()
                deleted.append(f.name)
                freed += st.st_size
            except OSError as e:
                logger.info("删除上传临时文件失败 %s: %s", f.name, e)
    except OSError:
        pass
    return {"deleted": len(deleted), "bytes": freed, "skipped": skipped,
            "names": deleted[:20]}


def _clean_orphan_strm(dry_run: bool) -> Dict[str, Any]:
    refs = _referenced_strm_paths()
    deleted: List[str] = []
    freed = 0
    now = time.time()
    try:
        for f in STRM_DIR.glob("*.strm"):
            if str(f.resolve()).lower() in refs:
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            # 刚生成的 STRM 可能马上要被入库引用，先跳过
            if (now - st.st_mtime) < MIN_ACTIVE_AGE_SECONDS:
                continue
            if dry_run:
                deleted.append(f.name)
                freed += st.st_size
                continue
            try:
                f.unlink()
                deleted.append(f.name)
                freed += st.st_size
            except OSError as e:
                logger.info("删除孤儿 STRM 失败 %s: %s", f.name, e)
    except OSError:
        pass
    return {"deleted": len(deleted), "bytes": freed, "names": deleted[:20]}


def _referenced_115_fids() -> set:
    """数据库里被引用的 115 文件/目录 fid 集合。

    来源：share_links.saved_file_id（转存后的真实 fid）。
    媒体库条目没有存 fid，靠 share_links 这条链间接指向。
    """
    from database import ShareLinkModel
    refs = set()
    try:
        # 默认 limit=500，库里可能更多；全量拿
        for row in ShareLinkModel.list_all(limit=100000):
            fid = str(row.get("saved_file_id") or "").strip()
            if fid:
                refs.add(fid)
    except Exception:
        logger.exception("读取 share_links.saved_file_id 失败")
    return refs


def _scan_cloud_tmp(client, root_cid: str, protected: set,
                    max_entries: int = CLOUD_TMP_MAX_PER_RUN) -> Dict[str, Any]:
    """递归扫描暂存区，判定哪些顶层条目可以整条删除。

    判定（从严）：
      - 递归展开顶层条目 → 收集所有文件的 fid
      - **只要有一个文件的 fid 在 protected 里，整条保留**（不删目录）
      - 空条目（0 文件，纯空壳目录）也算可删
      - 单个文件条目按其 fid 判定

    返回 {"entries": [...], "files": n, "bytes": b, "entries_bytes": ...}
    """
    empty = {"entries": [], "files": 0, "bytes": 0, "scanned": 0}
    if not client or not root_cid:
        return empty
    try:
        top = client.list_all_files(root_cid)
    except Exception:
        logger.exception("列暂存区顶层失败 cid=%s", root_cid)
        return empty

    out: List[Dict[str, Any]] = []
    total_files = 0
    total_bytes = 0

    def _walk(cid: str) -> List[Dict[str, Any]]:
        files: List[Dict[str, Any]] = []
        try:
            for it in client.list_all_files(cid):
                if it.get("is_directory"):
                    files.extend(_walk(str(it.get("cid") or "")))
                else:
                    files.append(it)
        except Exception:
            logger.info("递归暂存区子目录失败 cid=%s", cid)
        return files

    for it in top[:max_entries]:
        name = it.get("n") or ""
        if it.get("is_directory"):
            cid = str(it.get("cid") or "")
            files = _walk(cid) if cid else []
            fids = [str(f.get("fid") or "") for f in files if f.get("fid")]
            size = sum(int(f.get("s") or f.get("file_size") or 0) for f in files)
            if any(fid in protected for fid in fids):
                continue   # 含被引用文件 → 整条保留
            out.append({"kind": "dir", "name": name, "cid": cid,
                        "files": len(files), "bytes": size})
        else:
            fid = str(it.get("fid") or "")
            if fid and fid in protected:
                continue
            size = int(it.get("s") or it.get("file_size") or 0)
            out.append({"kind": "file", "name": name, "fid": fid,
                        "files": 1, "bytes": size})
        total_files += out[-1]["files"]
        total_bytes += out[-1]["bytes"]

    return {"entries": out, "files": total_files, "bytes": total_bytes,
            "scanned": len(top)}


def cloud_tmp_info(client=None) -> Dict[str, Any]:
    """网盘暂存区占用（只读扫描，不删东西）。"""
    root = _target_cid()
    if not root:
        return {"enabled": cloud_tmp_enabled(), "cid": "", "entries": 0,
                "files": 0, "bytes": 0, "items": [],
                "error": "未配置转存目录（target_cid）"}
    if client is None:
        try:
            from task_service import task_service
            client = task_service.client
        except Exception:
            client = None
    if client is None:
        return {"enabled": cloud_tmp_enabled(), "cid": root, "entries": 0,
                "files": 0, "bytes": 0, "items": [], "error": "115 未登录"}
    sc = _scan_cloud_tmp(client, root, protected=set())
    items = sorted(sc["entries"], key=lambda x: -x["bytes"])[:20]
    return {"enabled": cloud_tmp_enabled(), "cid": root,
            "entries": len(sc["entries"]), "files": sc["files"],
            "bytes": sc["bytes"],
            "items": [{"name": i["name"][:80], "files": i["files"],
                       "bytes": i["bytes"], "kind": i["kind"]} for i in items],
            "error": ""}


def _clean_cloud_tmp(client, dry_run: bool) -> Dict[str, Any]:
    """删除暂存区里**未被任何记录引用**的条目（目录整条删）。

    ⚠️ 115 的 rb/delete 对同一批快速连发会静默丢弃部分请求：
       接口仍返回 state=true，但条目其实没删（实测连发 12 条只生效 2~5 条）。
       所以这里逐条删 + 间隔 1.2s，并在整轮结束后**重新扫描复核**，
       把仍在的条目再删一轮（最多 3 轮），确保最终真的清空。
    """
    root = _target_cid()
    if not root:
        return {"deleted": 0, "bytes": 0, "files": 0, "names": [],
                "skipped": 0, "error": "未配置转存目录"}
    if client is None:
        return {"deleted": 0, "bytes": 0, "files": 0, "names": [],
                "skipped": 0, "error": "115 未登录"}
    protected = _referenced_115_fids()
    sc = _scan_cloud_tmp(client, root, protected)
    victims = sc["entries"]
    if dry_run or not victims:
        return {"deleted": 0, "bytes": 0, "files": 0, "names": [],
                "skipped": 0, "dry_run": dry_run,
                "would_delete": len(victims),
                "would_bytes": sc["bytes"],
                "names_preview": [v["name"][:60] for v in victims[:20]]}

    deleted = 0
    freed = 0
    files = 0
    names: List[str] = []
    failed: List[str] = []

    for rnd in range(3):
        if rnd:
            time.sleep(2.0)
            sc = _scan_cloud_tmp(client, root, protected)
        todo = sc["entries"]
        if not todo:
            break
        for v in todo:
            fid = v.get("cid") or v.get("fid") or ""
            if not fid:
                continue
            try:
                ok = bool(client.delete_files([fid]).get("state"))
            except Exception as e:
                ok = False
                logger.info("删除暂存区条目异常 %s: %s", v.get("name"), e)
            if ok:
                deleted += 1
                freed += int(v.get("bytes") or 0)
                files += int(v.get("files") or 0)
                names.append(v.get("name") or "")
            else:
                failed.append(v.get("name") or "")
            time.sleep(1.2)   # 连发会被 115 静默丢弃，必须留间隔

    # 最终复核：若还有残留，把名字带回去给前端看
    final = _scan_cloud_tmp(client, root, protected)
    remaining = [v["name"] for v in final["entries"]]
    return {"deleted": deleted, "bytes": freed, "files": files,
            "names": names[:20], "skipped": 0, "error": "",
            "remaining": len(remaining),
            "remaining_preview": remaining[:10],
            "failed": failed[:10]}


def _truncate_logs(max_mb: int, dry_run: bool) -> Dict[str, Any]:
    """超限日志保留尾部行，防止无限增长把磁盘写满。"""
    limit = max_mb * 1024 * 1024
    handled: List[Dict[str, Any]] = []
    freed = 0
    for name in LOG_FILES:
        p = DATA_DIR / name
        try:
            if not p.is_file():
                continue
            st = p.stat()
        except OSError:
            continue
        if st.st_size <= limit:
            continue
        handled.append({"name": name, "before": st.st_size})
        if dry_run:
            freed += st.st_size // 2
            continue
        try:
            with p.open("r", encoding="utf-8", errors="ignore") as fh:
                lines = fh.readlines()
            tail = lines[-DEFAULT_LOG_KEEP_LINES:]
            p.write_text("".join(tail), encoding="utf-8")
            after = p.stat().st_size
            freed += max(0, st.st_size - after)
            handled[-1]["after"] = after
        except Exception as e:
            logger.info("截断日志失败 %s: %s", name, e)
    return {"handled": handled, "bytes": freed}


def run(dry_run: bool = False, client=None) -> Dict[str, Any]:
    """执行一次清理。返回逐项明细，前端可直接展示。

    :param client: 115 客户端；只有传了才可能清网盘暂存区。
                   预演（dry_run）无视 cleanup_cloud_tmp 开关，总是扫描并报出
                   「会删什么」，让用户先看清楚再决定是否开开关。
    """
    started = datetime.now()
    uploads = _clean_uploads(upload_keep_hours(), dry_run)
    strm = _clean_orphan_strm(dry_run)
    logs = _truncate_logs(log_max_mb(), dry_run)
    if client is not None and (dry_run or cloud_tmp_enabled()):
        cloud = _clean_cloud_tmp(client, dry_run)
    else:
        cloud = {"enabled": cloud_tmp_enabled(), "skipped": "未启用",
                 "deleted": 0, "bytes": 0, "files": 0, "names": []}
    total_freed = (uploads["bytes"] + strm["bytes"] + logs["bytes"]
                   + int(cloud.get("bytes") or 0))
    result = {
        "dry_run": dry_run,
        "started_at": started.strftime("%Y-%m-%d %H:%M:%S"),
        "uploads": uploads,
        "strm_orphan": strm,
        "logs": logs,
        "cloud_tmp": cloud,
        "total_freed": total_freed,
        "total_freed_text": _human_size(total_freed),
    }
    if dry_run:
        logger.info("临时文件清理预演: %s", result["total_freed_text"])
    else:
        logger.info("临时文件清理完成: 释放 %s（uploads %d / STRM %d / 日志 %d / 网盘暂存 %d）",
                    result["total_freed_text"], uploads["deleted"],
                    strm["deleted"], len(logs["handled"]),
                    int(cloud.get("deleted") or 0))
        SettingsModel.set("cleanup_last_run", started.strftime("%Y-%m-%d %H:%M:%S"))
        SettingsModel.set("cleanup_last_result", result["total_freed_text"])
    return result


def _human_size(n: int) -> str:
    try:
        v = float(n or 0)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB"):
        if v < 1024 or unit == "GB":
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024
    return f"{v:.1f} GB"
