"""磁力补集：盘搜磁力 → 115 云下载 → 永久分享 → 删源 → STRM 补媒体库。

用户硬约束：**绝不能让下错的成人视频被创建分享**。因此：
  1. 提交前 Gate1（content_guard.check_candidate）严格校验，不通过连 115 都不碰；
  2. 下载完成后 Gate2 对真实文件再校验，不通过直接删文件，永不建分享；
  3. 分享前 Gate3（预审探测）+ 分享后审核状态复核，failed 立即取消分享并删文件；
  4. 总开关/写开关默认关，必须先手动预演并勾选；
  5. 所有 115 请求串行（_magnet_lock）+ 日配额，避免触发风控。

状态机（magnet_fill_tasks.status）：
    pending → submitted → downloading → downloaded → dl_guard_ok
    → sharing → audit_passed → strm_ok → completed
    异常：pre_reject / dl_reject / share_reject / failed / canceled / rolled_back
"""
import asyncio
import json
import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional

from database import (MagnetFillModel, MediaModel, SettingsModel,
                      ShareLinkModel, file_fingerprint)

logger = logging.getLogger(__name__)

_CONFIG_KEY = "magnet_fill_config"
_MAGNET_NOTES_PREFIX = "磁力补集"
_MAGNET_DIR_NAME = "磁力补集临时"

# 115 云下载任务状态的数字含义在不同接口不一致（实测 status=1 反而是「下载成功」），
# 因此以 cloud_task_status() 解析出的语义字段（display_status/status_text）为准，
# 下面三个常量仅作注释保留，不再参与判断。

# 单次推进最多做几个网络动作（monitor 每轮调用）
MAX_OPS_PER_ROUND = 2
# 任务失败后的重试冷却（秒）与最大重试次数
RETRY_DELAY = 1800
MAX_RETRY = 3
# 磁力搜索最多补几个缺集（防一次搜几十个关键词）
MAX_PREVIEW_EPISODES = 10
# 每个缺集最多保留几个候选
MAX_CANDIDATES_PER_EP = 6

_magnet_lock = threading.Lock()


def _default_config() -> Dict[str, Any]:
    return {
        "enabled": False,            # 后台监控总开关（默认关）
        "write_enabled": False,      # 写 115 总开关（默认关，必须显式打开才能 run）
        "delete_after_share": True,  # 分享成功后删除网盘源文件（用户要求，默认开）
        "daily_quota": 3,            # 每日最多新增几个下载任务
        "allow_pack": False,         # 是否允许合集/整包磁力
        "cid": "",                   # 保存目录 cid（空=自动取/建「磁力补集临时」）
        "extra_blacklist": [],       # 用户追加的成人/违规词
    }


def load_config() -> Dict[str, Any]:
    cfg = _default_config()
    try:
        raw = SettingsModel.get(_CONFIG_KEY, "") or ""
        if raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                cfg.update({k: v for k, v in data.items() if k in cfg})
    except Exception:
        logger.warning("读取磁力补集配置失败，使用默认配置", exc_info=True)
    for k in ("enabled", "write_enabled", "delete_after_share", "allow_pack"):
        cfg[k] = bool(cfg.get(k))
    try:
        cfg["daily_quota"] = max(0, min(20, int(cfg.get("daily_quota") or 0)))
    except (TypeError, ValueError):
        cfg["daily_quota"] = 3
    cfg["cid"] = str(cfg.get("cid") or "").strip()
    cfg["extra_blacklist"] = [str(x).strip() for x in (cfg.get("extra_blacklist") or [])
                              if str(x).strip()]
    return cfg


def save_config(data: Dict[str, Any]) -> Dict[str, Any]:
    cfg = load_config()
    for k in cfg:
        if k in data and data[k] is not None:
            cfg[k] = data[k]
    for k in ("enabled", "write_enabled", "delete_after_share", "allow_pack"):
        cfg[k] = bool(cfg.get(k))
    try:
        cfg["daily_quota"] = max(0, min(20, int(cfg.get("daily_quota") or 0)))
    except (TypeError, ValueError):
        cfg["daily_quota"] = 3
    cfg["cid"] = str(cfg.get("cid") or "").strip()
    cfg["extra_blacklist"] = [str(x).strip() for x in (cfg.get("extra_blacklist") or [])
                              if str(x).strip()]
    SettingsModel.set(_CONFIG_KEY, json.dumps(cfg, ensure_ascii=False))
    return cfg


def quota_info() -> Dict[str, Any]:
    cfg = load_config()
    used = MagnetFillModel.count_today()
    return {"daily_quota": cfg["daily_quota"], "used_today": used,
            "left": max(0, cfg["daily_quota"] - used),
            "active": MagnetFillModel.count_active()}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _task_service():
    from task_service import task_service
    return task_service


def _eps_in_library(tmdb_id: str, title: str, season: int) -> set:
    rows = MediaModel.list_by_work(tmdb_id=tmdb_id) if tmdb_id else []
    if not rows:
        rows = MediaModel.list_by_work(name=title)
    eps = set()
    for r in rows:
        try:
            r_season = int(r.get("season") or 1)
        except (TypeError, ValueError):
            r_season = 1
        if season and r_season != season:
            continue
        try:
            ep = int(r.get("episode") or 0)
        except (TypeError, ValueError):
            ep = 0
        if ep > 0:
            eps.add(ep)
    return eps


def _media_ctx(rows: List[Dict[str, Any]], title: str, season: int,
               episode: int) -> Dict[str, Any]:
    """从媒体库行构造 Gate 的上下文（含中英文别名、年份、海报）。"""
    aliases: List[str] = [title]
    year = 0
    category = "anime"
    tmdb_id = ""
    poster = ""
    for r in rows:
        n = str(r.get("name") or "").strip()
        if n and n not in aliases:
            aliases.append(n)
        try:
            y = int(r.get("year") or 0)
        except (TypeError, ValueError):
            y = 0
        if y and not year:
            year = y
        category = r.get("category") or category
        tmdb_id = tmdb_id or str(r.get("tmdb_id") or "")
        poster = poster or str(r.get("poster_url") or "")
    cfg = load_config()
    return {
        "title": title, "title_aliases": aliases, "year": year,
        "season": season, "episode": episode, "tmdb_id": tmdb_id,
        "allow_pack": bool(cfg.get("allow_pack")),
        "extra_blacklist": cfg.get("extra_blacklist") or [],
        "_category": category, "_poster": poster,
    }


def _media_info(ctx: Dict[str, Any], file_size: int = 0) -> Dict[str, Any]:
    """_generate_strm / _add_to_library 用的刮削信息快照。"""
    return {
        "title": ctx.get("title"),
        "category": ctx.get("_category") or "anime",
        "year": ctx.get("year") or None,
        "season": ctx.get("season"),
        "episode": ctx.get("episode"),
        "tmdb_id": ctx.get("tmdb_id") or None,
        "poster_url": ctx.get("_poster") or None,
        "file_size": file_size,
    }


def _missing_episodes(title: str, tmdb_id: str, season: int) -> Dict[str, Any]:
    """缺集计算（与 drama_service.fill_work 同逻辑）。"""
    eps = _eps_in_library(tmdb_id, title, season)
    total = 0
    if tmdb_id:
        try:
            import datetime as _dt
            import tmdb_service
            air = _run_sync(tmdb_service.get_tv_season_air_dates, tmdb_id, season)
            today = _dt.date.today().isoformat()
            aired = [int(e.get("episode") or 0) for e in (air or [])
                     if e.get("air_date") and e["air_date"] <= today]
            total = max(aired, default=0)
        except Exception:
            logger.warning("磁力补集读取 TMDB 集数失败: %s", title, exc_info=True)
    top_all = max(max(eps) if eps else 0, total or 0)
    missing = [i for i in range(1, top_all + 1) if i not in eps]
    return {"episodes": sorted(eps), "total": total, "top": top_all, "missing": missing}


def _run_sync(fn, *args, **kwargs):
    """在同步上下文里跑 async 函数（preview 由 HTTP 路由的线程池调用）。"""
    import inspect
    r = fn(*args, **kwargs)
    if inspect.iscoroutine(r):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(r)
        # 已有事件循环（FastAPI 主线程）→ 用新线程跑，避免嵌套
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(asyncio.run, r).result()
    return r


# ---------------------------------------------------------------------------
# 预演（零写入、零 115 请求）
# ---------------------------------------------------------------------------

def preview(title: str, tmdb_id: str = "", season: int = 1,
            episodes: Optional[List[int]] = None) -> Dict[str, Any]:
    """列出缺集与磁力候选，逐条给出 Gate1 结论。不写库、不碰 115。"""
    import content_guard
    import pansou_service

    t = (title or "").strip()
    out: Dict[str, Any] = {"title": t, "tmdb_id": tmdb_id, "season": season,
                           "missing": [], "candidates": [], "message": ""}
    if not t:
        out["message"] = "作品名为空"
        return out

    rows = MediaModel.list_by_work(tmdb_id=tmdb_id) if tmdb_id else []
    if not rows:
        rows = MediaModel.list_by_work(name=t)
    if not rows:
        out["message"] = f"媒体库里没有「{t}」，磁力补集只补已有作品"
        return out
    if not tmdb_id:
        for r in rows:
            if r.get("tmdb_id"):
                tmdb_id = str(r["tmdb_id"])
                break
    out["tmdb_id"] = tmdb_id

    info = _missing_episodes(t, tmdb_id, season)
    want = {int(x) for x in (episodes or []) if str(x).strip().isdigit()}
    missing = info["missing"]
    if want:
        missing = [x for x in missing if x in want]
    out["episodes"] = info["episodes"]
    out["missing"] = missing
    out["total"] = info["total"]
    if not missing:
        out["message"] = "该季没有缺集"
        return out
    if len(missing) > MAX_PREVIEW_EPISODES:
        out["message"] = (f"缺 {len(missing)} 集，本次只预演前 {MAX_PREVIEW_EPISODES} 集"
                          "（可指定 episodes 分批）")
        missing = missing[:MAX_PREVIEW_EPISODES]
        out["missing"] = missing

    cfg = pansou_service.load_config()
    api_base = cfg.get("api_base") or pansou_service.DEFAULT_API_BASE
    by_hash: Dict[str, Dict[str, Any]] = {}
    for ep in missing:
        for kw in (f"{t} {ep}", t):
            try:
                items = pansou_service.search_magnets(kw, api_base=api_base,
                                                      limit=pansou_service.MAX_LIMIT, cfg=cfg)
            except Exception:
                logger.warning("磁力搜索失败 kw=%s", kw, exc_info=True)
                continue
            for it in items:
                by_hash.setdefault(it["info_hash"], it)

    ctx_base = _media_ctx(rows, t, season, 0)
    for ep in missing:
        ctx = dict(ctx_base)
        ctx["episode"] = ep
        picked = 0
        for ih, it in by_hash.items():
            gate = content_guard.check_candidate(it.get("note") or "", it.get("url") or "", ctx)
            if not gate.get("ok"):
                continue
            out["candidates"].append({
                "episode": ep, "info_hash": ih, "magnet": it.get("url"),
                "note": it.get("note") or "", "source": it.get("source") or "",
                "datetime": it.get("datetime") or "",
                "gate": {"ok": True, "weak": bool(gate.get("episodes") and not
                                                  (gate.get("episodes") or {}).get("singles"))},
            })
            picked += 1
            if picked >= MAX_CANDIDATES_PER_EP:
                break
        if picked == 0:
            # 给出拒绝原因样本，帮用户判断是词表误杀还是源里真没有
            reasons = []
            for ih, it in by_hash.items():
                gate = content_guard.check_candidate(it.get("note") or "",
                                                     it.get("url") or "", ctx)
                if gate.get("reason") and gate["reason"] not in reasons:
                    reasons.append(f"{gate.get('stage')}: {gate['reason']}")
                if len(reasons) >= 3:
                    break
            out.setdefault("rejected_samples", {})[str(ep)] = reasons

    if not out["candidates"]:
        out["message"] = out["message"] or "盘搜磁力里没有通过内容校验的候选"
    return out


# ---------------------------------------------------------------------------
# 提交（写 pending 行）
# ---------------------------------------------------------------------------

def submit(items: List[Dict[str, Any]], title: str, tmdb_id: str = "",
           season: int = 1, year: int = 0, category: str = "",
           poster: str = "") -> Dict[str, Any]:
    """把用户勾选的候选写成 pending 任务。只写本地库，不碰 115。

    **服务端权威重跑 Gate1**：不信任前端回传的 gate 字段，
    同一套 content_guard.check_candidate 在这里再判一次。
    """
    import content_guard

    cfg = load_config()
    left = max(0, cfg["daily_quota"] - MagnetFillModel.count_today())
    rows = MediaModel.list_by_work(tmdb_id=tmdb_id) if tmdb_id else []
    if not rows:
        rows = MediaModel.list_by_work(name=title)
    ctx_base = _media_ctx(rows, title, season, 0)
    created, skipped, rejected = 0, 0, 0
    details: List[Dict[str, Any]] = []
    for it in (items or []):
        ih = str(it.get("info_hash") or "").strip().lower()
        try:
            ep = int(it.get("episode") or 0)
        except (TypeError, ValueError):
            ep = 0
        magnet = str(it.get("magnet") or it.get("url") or "").strip()
        if not ih or ep <= 0 or not magnet.startswith("magnet:"):
            rejected += 1
            details.append({"info_hash": ih, "episode": ep, "result": "参数不完整"})
            continue
        if left <= 0:
            skipped += 1
            details.append({"info_hash": ih, "episode": ep, "result": "超出日配额"})
            continue
        # 服务端重跑 Gate1（防伪造请求绕过前端预演）
        ctx = dict(ctx_base)
        ctx["episode"] = ep
        gate = content_guard.check_candidate(str(it.get("note") or ""), magnet, ctx)
        if not gate.get("ok"):
            rejected += 1
            details.append({"info_hash": ih, "episode": ep,
                            "result": f"Gate1 拒绝（{gate.get('stage')}）：{gate.get('reason')}"})
            continue
        if MagnetFillModel.find(ih, tmdb_id, season, ep):
            skipped += 1
            details.append({"info_hash": ih, "episode": ep, "result": "已存在同任务"})
            continue
        tid = MagnetFillModel.create(
            work_title=title, tmdb_id=tmdb_id, category=category,
            season=season, episode=ep, work_year=year,
            info_hash=ih, magnet_url=magnet,
            source_note=str(it.get("note") or "")[:500],
            source_plugin=str(it.get("source") or "")[:100],
            guard_stage="", guard_json=json.dumps(
                {"gate": {"ok": True, "weak": bool(
                    (gate.get("episodes") or {}) and
                    not (gate.get("episodes") or {}).get("singles")),
                    "server_recheck": True}}, ensure_ascii=False),
            status="pending")
        if tid:
            created += 1
            left -= 1
            details.append({"id": tid, "info_hash": ih, "episode": ep, "result": "已创建"})
        else:
            skipped += 1
            details.append({"info_hash": ih, "episode": ep, "result": "唯一键冲突"})
    return {"created": created, "skipped": skipped, "rejected": rejected,
            "details": details, "quota": quota_info()}


# ---------------------------------------------------------------------------
# 保存目录
# ---------------------------------------------------------------------------

def ensure_save_dir(client) -> str:
    """取/建「磁力补集临时」目录，回写 settings。返回 cid；失败返回 ''。"""
    cfg = load_config()
    if cfg.get("cid"):
        return cfg["cid"]
    try:
        r = client.get_cid_by_path(f"/{_MAGNET_DIR_NAME}")
        cid = ((r.get("data") or {}).get("cid") if isinstance(r.get("data"), dict) else None) \
            or r.get("cid")
        if r.get("state") and cid:
            save_config({"cid": str(cid)})
            return str(cid)
    except Exception:
        logger.warning("按路径查磁力补集目录失败", exc_info=True)
    try:
        from task_service import task_service as ts
        cid = ts._ensure_dir(client, "0", _MAGNET_DIR_NAME)
        if cid:
            save_config({"cid": str(cid)})
            return str(cid)
    except Exception:
        logger.exception("创建磁力补集目录失败")
    return ""


def _dir_ids(client, cid: str) -> set:
    try:
        return {str(it.get("fid") or it.get("cid") or it.get("id"))
                for it in client.list_all_files(cid)}
    except Exception:
        logger.warning("列磁力补集目录失败 cid=%s", cid, exc_info=True)
        return set()


# ---------------------------------------------------------------------------
# 状态机推进
# ---------------------------------------------------------------------------

def _guard_ctx(task: Dict[str, Any]) -> Dict[str, Any]:
    rows = MediaModel.list_by_work(tmdb_id=task.get("tmdb_id") or "") if task.get("tmdb_id") else []
    if not rows:
        rows = MediaModel.list_by_work(name=task.get("work_title") or "")
    ctx = _media_ctx(rows, task.get("work_title") or "", int(task.get("season") or 1),
                     int(task.get("episode") or 0))
    ctx["source_note"] = task.get("source_note") or ""
    return ctx


def _fail(task: Dict[str, Any], reason: str, *, retryable: bool = False,
          status: str = "failed"):
    tid = task["id"]
    retry = int(task.get("retry_count") or 0)
    if retryable and status == "failed" and retry < MAX_RETRY:
        MagnetFillModel.update(
            tid, status="pending", fail_reason=reason, retry_count=retry + 1,
            next_retry_at=time.strftime("%Y-%m-%d %H:%M:%S",
                                        time.localtime(time.time() + RETRY_DELAY)))
    else:
        MagnetFillModel.update(tid, status=status, fail_reason=reason)
    logger.warning("磁力补集任务 %s → %s：%s", tid, status, reason)
    return {"task": tid, "status": status, "reason": reason}


def _delete_file(client, fid: str):
    if not fid:
        return
    try:
        client.delete_files([fid])
    except Exception:
        logger.warning("删除磁力补集文件失败: %s", fid, exc_info=True)


def _find_downloaded(task: Dict[str, Any], client, cid: str) -> Optional[Dict[str, Any]]:
    """在磁力补集目录里定位本次下载的视频文件（fid diff + Gate2）。"""
    import content_guard
    from library_service import scan_videos

    pre: set = set()
    try:
        pre = set((json.loads(task.get("guard_json") or "{}") or {}).get("pre_ids") or [])
    except Exception:
        pre = set()
    ctx = _guard_ctx(task)
    videos = scan_videos(client, cid)
    fresh = [v for v in videos if str(v.get("fid")) not in pre]
    if not fresh:
        fresh = videos  # 快照丢失时退化为全目录扫描，但必须过 Gate2
    passed: List[Dict[str, Any]] = []
    for v in fresh:
        g = content_guard.check_file(v.get("name") or "", int(v.get("size") or 0), ctx)
        if g.get("ok"):
            passed.append(v)
    if not passed:
        return None
    passed.sort(key=lambda v: -int(v.get("size") or 0))
    return passed[0]


def _advance_pending(task: Dict[str, Any], client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """pending → 提交 115 云下载。"""
    cid = ensure_save_dir(client)
    pre = sorted(_dir_ids(client, cid)) if cid else []
    resp = client.cloud_download_add_url(task["magnet_url"], cid)
    msg = str(resp.get("message") or "")
    ok = bool(resp.get("ok")) or ("已存在" in msg) or ("exist" in msg.lower())
    if not ok:
        errno = resp.get("errno")
        if errno == 4200041:
            from task_service import _block_receive
            _block_receive("云下载触发 4200041")
            return _fail(task, f"115 限制接收（4200041）：{msg}", retryable=True)
        if errno == 4200040:
            return _fail(task, f"115 限制分享/风控（4200040）：{msg}", retryable=True)
        return _fail(task, f"添加云下载失败：{msg or '未知错误'}", retryable=False)
    # 记录下载前目录快照，供完成后 diff
    try:
        gj = json.loads(task.get("guard_json") or "{}") or {}
    except Exception:
        gj = {}
    gj["pre_ids"] = pre
    MagnetFillModel.update(task["id"], status="submitted", cloud_state="",
                           guard_json=json.dumps(gj, ensure_ascii=False))
    return {"task": task["id"], "status": "submitted"}


def _advance_cloud(task: Dict[str, Any], client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """submitted/downloading → 查 115 任务状态；完成则定位文件并跑 Gate2。"""
    import content_guard

    resp = client.cloud_download_task(task["info_hash"])
    if not resp.get("ok"):
        # 查单个失败时退回任务列表按 info_hash 找
        lst = client.cloud_download_task_list(page=1, page_size=100, stat=0)
        raw = resp.get("raw")
        items = []
        if lst.get("ok") and isinstance(lst.get("raw"), dict):
            data = lst["raw"].get("data")
            if isinstance(data, dict):
                items = data.get("list") or data.get("tasks") or []
            elif isinstance(data, list):
                items = data
        hit = next((it for it in items if isinstance(it, dict) and
                    str(it.get("info_hash") or "").lower() == task["info_hash"]), None)
        if not hit:
            # 查询失败且列表里查不到：保持原状态，下轮再查
            return {"task": task["id"], "status": task.get("status"), "skip": True}
        resp = {"ok": True, "raw": {"data": hit}}
        raw = resp["raw"]

    stat = client.cloud_task_status(resp)
    state = stat.get("state") or "unknown"
    cloud_state = json.dumps(stat, ensure_ascii=False)[:200]
    if state == "failed":
        return _fail(task, f"115 云下载失败（{stat.get('text') or stat.get('stat')}）",
                     retryable=True)
    if state != "done":
        if task.get("status") != "downloading":
            MagnetFillModel.update(task["id"], status="downloading", cloud_state=cloud_state)
            return {"task": task["id"], "status": "downloading"}
        MagnetFillModel.update(task["id"], cloud_state=cloud_state)
        return {"task": task["id"], "status": "downloading", "skip": True}

    # 已完成
    cid = ensure_save_dir(client)
    info = client.cloud_task_file(resp)
    found = None
    if info and info.get("file_id"):
        # 任务返回的 file_id 可能是目录或文件，统一按目录扫一遍再筛
        from library_service import scan_videos
        vids = scan_videos(client, cid) if cid else []
        found = next((v for v in vids if str(v.get("fid")) == info["file_id"]), None)
        if not found and info.get("name"):
            found = next((v for v in vids if v.get("name") == info["name"]), None)
    if not found and cid:
        found = _find_downloaded(task, client, cid)
    if not found and info and info.get("file_id"):
        # 目录扫描里没找到（文件可能落在默认目录而非 wp_path_id），
        # 直接按 fid 取文件信息。注意 115 /files/file 的 data 是**列表**。
        try:
            meta = client.get_file_info(str(info["file_id"]))
            if meta.get("state"):
                rows = meta.get("data")
                if isinstance(rows, list) and rows:
                    rows = rows[0]
                if isinstance(rows, dict) and rows.get("n"):
                    found = {"fid": str(info["file_id"]), "name": rows["n"],
                             "size": int(rows.get("s") or info.get("size") or 0)}
        except Exception:
            logger.warning("按 fid 取文件信息失败: %s", info["file_id"], exc_info=True)
    if not found:
        return _fail(task, "下载完成但在磁力补集目录里找不到匹配的视频文件",
                     retryable=False, status="dl_reject")

    gate = content_guard.check_file(found.get("name") or "",
                                    int(found.get("size") or 0), _guard_ctx(task))
    if not gate.get("ok"):
        _delete_file(client, str(found.get("fid")))
        return _fail(task, f"下载后校验不通过（{gate.get('stage')}）：{gate.get('reason')}",
                     retryable=False, status="dl_reject")

    MagnetFillModel.update(task["id"], status="dl_guard_ok", cloud_state=cloud_state,
                           cloud_file_id=str(found.get("fid") or ""),
                           cloud_file_name=found.get("name") or "",
                           cloud_file_size=int(found.get("size") or 0))
    return {"task": task["id"], "status": "dl_guard_ok"}


def _advance_share(task: Dict[str, Any], client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """dl_guard_ok → 建永久分享 → 查审核（pending 留在 sharing）。"""
    fid = str(task.get("cloud_file_id") or "")
    if not fid:
        return _fail(task, "缺少下载文件 id", retryable=False, status="dl_reject")
    ts = _task_service()
    made = ts._make_share_link([fid])
    if not made:
        return _fail(task, "创建 115 分享失败（可能触发限制分享）", retryable=True)
    sc, rc, link = made
    MagnetFillModel.update(task["id"], status="sharing", my_share_code=sc,
                           my_receive_code=rc, my_share_link=link,
                           audit_status="pending")
    audit = ts._check_audit_status(sc)
    return _after_audit(task["id"], sc, audit)


def _after_audit(tid: int, share_code: str, audit: str) -> Dict[str, Any]:
    task = MagnetFillModel.get(tid)
    if not task:
        return {"task": tid, "status": "missing"}
    ts = _task_service()
    client = ts._client_or_none()
    if audit == "failed":
        from task_service import _auto_cancel_allowed
        allowed, why = _auto_cancel_allowed()
        if allowed and client:
            try:
                client.cancel_share(share_code)
            except Exception:
                logger.warning("取消磁力补集分享失败: %s", share_code, exc_info=True)
        _delete_file(client, str(task.get("cloud_file_id") or ""))
        return _fail(task, "分享审核未通过，已取消分享并删除文件",
                     retryable=False, status="share_reject")
    if audit != "passed":
        MagnetFillModel.update(tid, audit_status=audit or "pending")
        return {"task": tid, "status": "sharing", "audit": audit}
    MagnetFillModel.update(tid, status="audit_passed", audit_status="passed")
    return _advance_strm(MagnetFillModel.get(tid) or task)


def _advance_strm(task: Dict[str, Any]) -> Dict[str, Any]:
    """audit_passed → 建 share_links 行 + STRM（含入库/上传）。"""
    ts = _task_service()
    fid = str(task.get("cloud_file_id") or "")
    name = task.get("cloud_file_name") or f"ep{task.get('episode')}.mp4"
    size = int(task.get("cloud_file_size") or 0)
    ctx = _guard_ctx(task)
    info = _media_info(ctx, size)
    link_id = task.get("share_link_id")
    if not link_id:
        link_id = ShareLinkModel.create(
            original_link=task["magnet_url"], file_name=name, file_size=size,
            file_fp=file_fingerprint(name, size), notes=_MAGNET_NOTES_PREFIX)
        ShareLinkModel.update(link_id, status="shared", saved_file_id=fid,
                              my_share_code=task.get("my_share_code"),
                              my_share_link=task.get("my_share_link"),
                              my_receive_code=task.get("my_receive_code"),
                              audit_status="passed")
        MagnetFillModel.update(task["id"], share_link_id=link_id)
    ts._generate_strm(link_id, "", name, info, file_size=size,
                      strm_base_name=ts._standard_stem(info, name),
                      force_redirect=True)
    strm_path = (ShareLinkModel.get(link_id) or {}).get("strm_path")
    if not strm_path:
        return _fail(task, "STRM 生成失败", retryable=True)
    MagnetFillModel.update(task["id"], status="strm_ok", strm_path=strm_path,
                           share_link_id=link_id)
    return {"task": task["id"], "status": "strm_ok"}


def _prune_empty_dirs(client, cid: str):
    """清掉本次新建的空目录（115 云下载单文件也会套一层同名文件夹）。

    实测 2026-12-03：目录不能用 rb/delete 的 fid[] / cid[] 数组形态删，
    只认裸 `fid=<cid值>` 单值形态，故这里直接发原始请求。
    """
    if not cid:
        return
    try:
        for it in client.list_all_files(cid):
            sub = str(it.get("cid") or "")
            if not sub or it.get("fid"):
                continue
            if client.list_all_files(sub):
                continue
            try:
                r = client.client.post(f"{client.BASE_URL}/rb/delete",
                                       data={"fid": sub, "ignore_warn": "1"})
                if not (r.json() or {}).get("state"):
                    logger.warning("删空目录失败: %s %s", sub, r.text[:120])
                else:
                    logger.info("已清理磁力补集空目录: %s %s", sub, it.get("n"))
            except Exception:
                logger.warning("删空目录异常: %s", sub, exc_info=True)
    except Exception:
        logger.warning("扫描磁力补集空目录失败 cid=%s", cid, exc_info=True)


def _advance_complete(task: Dict[str, Any], client, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """strm_ok → 可选删源 → completed。"""
    fid = str(task.get("cloud_file_id") or "")
    if cfg.get("delete_after_share") and fid:
        _delete_file(client, fid)
        MagnetFillModel.update(task["id"], source_deleted=1)
        _prune_empty_dirs(client, ensure_save_dir(client))
    MagnetFillModel.update(task["id"], status="completed")
    return {"task": task["id"], "status": "completed"}


def _recheck_audit(task: Dict[str, Any], client) -> Optional[Dict[str, Any]]:
    """sharing 状态的任务复查审核；审核接口要求自己有分享码。"""
    sc = task.get("my_share_code") or ""
    if not sc:
        return None
    ts = _task_service()
    audit = ts._check_audit_status(sc)
    if audit in ("passed", "failed"):
        return _after_audit(task["id"], sc, audit)
    MagnetFillModel.update(task["id"], audit_status=audit or "pending")
    return None


def advance(task: Dict[str, Any], cfg: Optional[Dict[str, Any]] = None,
            client=None) -> Dict[str, Any]:
    """按当前状态推进一步（同步阻塞，调用方用 to_thread）。"""
    cfg = cfg or load_config()
    ts = _task_service()
    client = client or ts._client_or_none()
    if not client:
        return {"task": task["id"], "status": task.get("status"), "error": "115 未登录"}
    status = task.get("status") or "pending"
    try:
        if status == "pending":
            return _advance_pending(task, client, cfg)
        if status in ("submitted", "downloading"):
            return _advance_cloud(task, client, cfg)
        if status == "dl_guard_ok":
            return _advance_share(task, client, cfg)
        if status == "sharing":
            r = _recheck_audit(task, client)
            return r or {"task": task["id"], "status": "sharing", "skip": True}
        if status == "audit_passed":
            return _advance_strm(task)
        if status == "strm_ok":
            return _advance_complete(task, client, cfg)
    except Exception as e:
        logger.exception("磁力补集推进异常 task=%s", task.get("id"))
        return _fail(task, f"推进异常：{e}", retryable=True)
    return {"task": task["id"], "status": status, "skip": True}


def poll_once(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """monitor 每轮入口：挑活跃任务推进，最多 MAX_OPS_PER_ROUND 个网络动作。"""
    if not _magnet_lock.acquire(blocking=False):
        return {"ok": False, "error": "另一轮磁力补集仍在运行"}
    try:
        cfg = cfg or load_config()
        if not cfg.get("enabled"):
            return {"ok": False, "error": "磁力补集未开启"}
        tasks = MagnetFillModel.list_active(limit=30)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        ops = 0
        results: List[Dict[str, Any]] = []
        for task in tasks:
            nra = str(task.get("next_retry_at") or "")
            if nra and nra > now:
                continue
            if ops >= MAX_OPS_PER_ROUND:
                break
            r = advance(task, cfg)
            results.append(r)
            if not r.get("skip"):
                ops += 1
                if r.get("status") in ("submitted", "downloading", "sharing"):
                    time.sleep(1.5)  # 115 请求间隔
        return {"ok": True, "advanced": len(results), "ops": ops, "results": results}
    finally:
        _magnet_lock.release()


def cancel(task_id: int) -> Dict[str, Any]:
    """人工取消：只改状态，不动 115 上的文件（提示用户自行清理）。"""
    task = MagnetFillModel.get(task_id)
    if not task:
        return {"ok": False, "error": "任务不存在"}
    if task.get("status") in MagnetFillModel.FINAL_STATUSES:
        return {"ok": False, "error": f"任务已是终态：{task.get('status')}"}
    MagnetFillModel.update(task_id, status="canceled", fail_reason="用户手动取消")
    return {"ok": True, "task": task_id, "status": "canceled"}


def retry(task_id: int) -> Dict[str, Any]:
    """人工重试：把失败任务改回 pending（保留磁力链接）。"""
    task = MagnetFillModel.get(task_id)
    if not task:
        return {"ok": False, "error": "任务不存在"}
    if task.get("status") not in ("failed", "pre_reject", "dl_reject", "share_reject",
                                  "canceled", "rolled_back"):
        return {"ok": False, "error": f"当前状态不可重试：{task.get('status')}"}
    MagnetFillModel.update(task_id, status="pending", fail_reason="",
                           retry_count=0, next_retry_at=None)
    return {"ok": True, "task": task_id, "status": "pending"}


def list_tasks(limit: int = 200) -> List[Dict[str, Any]]:
    rows = MagnetFillModel.list(limit=limit)
    for r in rows:
        try:
            r["gate"] = (json.loads(r.get("guard_json") or "{}") or {}).get("gate") or {}
        except Exception:
            r["gate"] = {}
        r.pop("guard_json", None)
        r.pop("magnet_url", None)
    return rows
