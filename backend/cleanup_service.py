"""模块 C：清理账号里违规的历史分享。

扫描「我的分享」全量列表（slist），筛选违规分享，逐条取消（updateshare action=cancel）。

判定依据（2026-11 实测，与 APP「链接分享」页标红「违规」一致）：
  share_state = 6    分享本身被官方封禁失效 → 清理
  have_vio_file = 1  内含违规文件（APP 标红「违规」），分享本身仍正常 → 也清理
  share_state = 7    已过期 → 默认不清理，extra_states=[7] 可连它一起取消
"""
import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Dict, Any, List, Optional

from p115_client import P115Client
from database import TaskModel, ShareLinkModel, SettingsModel, file_fingerprint

logger = logging.getLogger(__name__)

# 分享本身失效的状态码（官方封禁，链接打不开）
VIOLATION_STATES = {6}
# APP 里标红「违规」的另一依据：内含违规文件（have_vio_file=1）。
# 这类分享 share_state 仍为 1（正常）但内容已被标记违规，默认一并清理。
CLEAN_HAVE_VIO_FILE = True
# 整理模块产出的分享（notes 以此开头）不因 have_vio_file 被自动取消——
# 实测这类分享的 have_vio_file 会偶发置 1，但内容本身正常，取消了会连播放一起挂。
PROTECTED_NOTES_PREFIX = "整理分享自动生成"
# 保护范围：整理产出的分享 + 任何仍在库里登记着、且对应文件还在自己网盘里的分享。
# 后者很重要——之前自动取消把「自己的分享」干掉后，播放链路虽然有兜底但会多绕一层；
# 更关键的是有些记录 notes 为空（如单文件转存产生的 my_share_code），不在前缀白名单里，
# 会被误判为违规而取消掉（实测 2026-11-30 取消了 swlflzr3nzj / swlfyra3nzj）。
PROTECT_SHARES_WITH_LIVE_FILES = True
# 保护范围再放宽一档：只要库里还有记录指向这个 my_share_code，就视为「在用」，
# 不自动取消。取消 = 播放立刻断链，而自动清理判定的 have_vio_file 本身就有误报。
PROTECT_REGISTERED_SHARES = True
# 防风控：每条取消之间的间隔（秒）
CANCEL_INTERVAL = float(__import__("os").getenv("CLEANUP_CANCEL_INTERVAL", "2"))


def _auto_cancel_gate():
    """自动取消分享的总闸。返回 (是否允许, 不允许的原因)。

    延迟导入 task_service 以避免循环导入（task_service 只在函数内 import cleanup_service）。
    总闸规则见 task_service._auto_cancel_allowed：
      - 用户在设置里显式关掉「自动取消分享」→ 一律不取消
      - 115 返回 4200040「你已被限制分享」→ 熔断期内一律不取消
    """
    from task_service import _auto_cancel_allowed
    return _auto_cancel_allowed()


def _is_violation(s: Dict[str, Any], target_states: set, include_vio_file: bool,
                  protected: Optional[set] = None) -> bool:
    st = int(s.get("share_state") or 0)
    if st in target_states:
        return True
    if include_vio_file and int(s.get("have_vio_file") or 0) == 1:
        # 整理产出的分享（自己生成的作品目录）不因 have_vio_file 被误判取消。
        # 实测 2026-11-30：这类分享的 have_vio_file 会偶发置 1，但内容正常。
        if protected and s.get("share_code") in protected:
            return False
        return True
    return False


def _protected_share_codes() -> set:
    """保护白名单——这些分享不参与 have_vio_file 取消。

    含三类：
      ① notes 以「整理分享自动生成」开头的整理产出分享；
      ② 库里登记过、且对应文件仍在自己网盘里的分享（saved_file_id 非空）；
      ③ 库里登记过的所有 my_share_code（只要还在用就不自动取消）。
    """
    try:
        codes = set(ShareLinkModel.get_share_codes_by_notes_prefix(PROTECTED_NOTES_PREFIX))
    except Exception:
        logger.warning("读取保护白名单失败", exc_info=True)
        codes = set()
    if PROTECT_SHARES_WITH_LIVE_FILES:
        try:
            codes |= ShareLinkModel.get_share_codes_with_saved_file()
        except Exception:
            logger.warning("读取存活文件白名单失败", exc_info=True)
    if PROTECT_REGISTERED_SHARES:
        try:
            codes |= ShareLinkModel.get_all_registered_share_codes()
        except Exception:
            logger.warning("读取在用分享白名单失败", exc_info=True)
    return codes


def scan_shares(client: P115Client, target_states: Optional[set] = None,
                include_vio_file: bool = CLEAN_HAVE_VIO_FILE,
                protected: Optional[set] = None) -> Dict[str, Any]:
    """扫描全部历史分享，返回按状态分组的统计与违规明细。"""
    all_shares = client.list_all_my_shares()
    by_state: Dict[int, List[Dict[str, Any]]] = {}
    for s in all_shares:
        st = int(s.get("share_state") or 0)
        by_state.setdefault(st, []).append(s)
    ts = target_states if target_states is not None else set(VIOLATION_STATES)
    if protected is None:
        protected = _protected_share_codes()
    violations = [s for s in all_shares if _is_violation(s, ts, include_vio_file, protected)]
    skipped = [s for s in all_shares
               if s.get("share_code") in protected
               and int(s.get("share_state") or 0) not in ts
               and int(s.get("have_vio_file") or 0) == 1]
    return {
        "total": len(all_shares),
        "all": all_shares,
        "state_counts": {k: len(v) for k, v in by_state.items()},
        "vio_file_count": sum(1 for s in all_shares if int(s.get("have_vio_file") or 0) == 1),
        "violations": violations,
        "protected_skipped": skipped,
    }


def _remember_violation(client: P115Client, share_code: str, title: Optional[str]):
    """取消违规分享后，把文件指纹/SHA1 记入库，后续同文件转存时自动跳过。

    用 share/snap 拉取分享内文件列表的 n/s/sha，写入 share_links 并标 audit_status=failed。
    已有记录则幂等更新为 failed，不重复入库。
    """
    try:
        snap = client.get_share_info(share_code)
        files = (snap.get("data") or {}).get("list") or []
        notes = "历史清理违规，记忆跳过"
        for f in files:
            if not isinstance(f, dict):
                continue
            n = f.get("n") or f.get("fn") or ""
            s = f.get("s") or f.get("fs") or 0
            try:
                s = int(s)
            except (TypeError, ValueError):
                s = 0
            sha = (f.get("sha") or f.get("sha1") or "").strip().upper() or None
            if not n:
                continue
            fp = file_fingerprint(n, s)
            existing = ShareLinkModel.find_history(fp, sha)
            if existing:
                if existing.get("audit_status") != "failed":
                    ShareLinkModel.update(existing["id"], audit_status="failed",
                                          status="canceled", notes=notes)
                continue
            lid = ShareLinkModel.create(
                original_link=f"https://115.com/s/{share_code}",
                share_code=share_code,
                file_name=title or n,
                file_size=s,
                file_fp=fp,
                file_sha=sha,
                notes=notes,
            )
            ShareLinkModel.update(lid, audit_status="failed", status="canceled")
    except Exception:
        logger.exception(f"回写违规记忆失败: {share_code}")


async def cleanup_violations(task_id: int, client: Optional[P115Client],
                             dry_run: bool = True, extra_states: Optional[List[int]] = None):
    """取消违规分享。

    :param dry_run: True=只扫描并返回将要取消的清单，不实际取消
    :param extra_states: 额外要清理的状态码（如 [7] 连已过期一起取消）
    """
    if not client:
        TaskModel.update(task_id, status="failed", message="未登录 115 账号")
        return
    target_states = set(VIOLATION_STATES) | set(extra_states or [])
    TaskModel.update(task_id, status="running", progress=0,
                     message=f"扫描全部历史分享（dry_run={dry_run}）")

    scan = scan_shares(client, target_states=target_states, include_vio_file=CLEAN_HAVE_VIO_FILE)
    targets = scan["violations"]
    skipped_protected = scan.get("protected_skipped") or []

    TaskModel.update(task_id, total=len(targets), progress=0,
                     message=f"扫描完成：共 {scan['total']} 条，待清理 {len(targets)} 条"
                             f"（状态 {sorted(target_states)} 或内含违规文件 have_vio_file=1）"
                             f"，保护跳过 {len(skipped_protected)} 条整理分享")

    preview = [{
        "share_code": s.get("share_code"),
        "share_title": s.get("share_title"),
        "share_state": s.get("share_state"),
        "share_state_text": s.get("share_state_text"),
        "have_vio_file": s.get("have_vio_file"),
        "create_time": s.get("create_time"),
    } for s in targets]

    if dry_run:
        TaskModel.update(task_id, status="completed", progress=len(targets),
                         message=f"预演完成：将取消 {len(targets)} 条违规分享（含 {scan['vio_file_count']} 条内含违规文件，未实际执行）"
                                 f"，保护跳过 {len(skipped_protected)} 条整理分享",
                         result=_json({"dry_run": True, "to_cancel": preview,
                                       "state_counts": scan["state_counts"],
                                       "vio_file_count": scan["vio_file_count"],
                                       "protected_skipped": [
                                           {"share_code": s.get("share_code"),
                                            "share_title": s.get("share_title")}
                                           for s in skipped_protected]}))
        return

    success, fail = 0, 0
    # 自动取消总闸：用户手动关掉、或 115 限制分享（4200040）期间一律停手，
    # 只把待清理清单给用户看，不真去 cancel。
    allowed, blocked_reason = _auto_cancel_gate()
    if not allowed:
        TaskModel.update(task_id, status="completed", progress=len(targets),
                         message=f"已暂停取消分享（{blocked_reason}）："
                                 f"共 {len(targets)} 条待清理，未实际执行",
                         result=_json({"dry_run": False, "canceled": [],
                                       "paused": True, "paused_reason": blocked_reason,
                                       "to_cancel": preview,
                                       "state_counts": scan["state_counts"],
                                       "vio_file_count": scan["vio_file_count"]}))
        return

    for idx, s in enumerate(targets):
        code = s.get("share_code")
        title = s.get("share_title")
        try:
            r = client.cancel_share(code)
            if r.get("state"):
                success += 1
                logger.info(f"已取消分享 {code} ({title})")
                # 回写违规记忆：snap 取文件的 sha/指纹入库，后续同文件转存时自动跳过
                _remember_violation(client, code, title)
            else:
                fail += 1
                logger.warning(f"取消分享失败 {code}: {r.get('error') or r}")
        except Exception as e:
            fail += 1
            logger.exception(f"取消分享异常 {code}: {e}")
        TaskModel.update(task_id, progress=idx + 1,
                         message=f"取消中 {idx + 1}/{len(targets)}：{title}")
        if idx < len(targets) - 1:
            await asyncio.sleep(CANCEL_INTERVAL)

    TaskModel.update(task_id, status="completed", progress=len(targets),
                     message=f"清理完成：成功 {success}，失败 {fail}",
                     result=_json({"success": success, "failed": fail, "canceled": preview}))


def _json(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


# ---------- 违规分享自动监控 ----------

# 监控运行状态（供接口查询）。
# 落 settings 表持久化 —— 之前只存内存，守护进程一重启「已自动取消 N 条」就归零，
# 用户在界面上看不到任何"监控干过活"的痕迹，以为监控没生效。
_MONITOR_STATE_KEY = "vio_monitor_state"

_monitor_state = {
    "enabled": True,
    "interval": 300,          # 秒
    "last_scan": None,        # 时间戳
    "last_total": 0,
    "last_violations": 0,
    "canceled_total": 0,      # 累计自动取消数
    "last_canceled": [],
    "running": False,
    "error": "",
    "paused_reason": "",      # 自动取消被暂停的原因（总闸拦截时写入）
}

DEFAULT_INTERVAL = 300
MIN_INTERVAL = 60


def _load_monitor_state():
    """从 settings 表恢复监控运行状态。"""
    try:
        raw = SettingsModel.get(_MONITOR_STATE_KEY, "") or ""
        if not raw:
            return
        data = json.loads(raw)
        if isinstance(data, dict):
            for k in ("last_scan", "last_total", "last_violations",
                      "canceled_total", "last_canceled", "paused_reason"):
                if k in data:
                    _monitor_state[k] = data[k]
    except Exception:
        logger.warning("恢复违规监控状态失败", exc_info=True)


def _save_monitor_state():
    """把监控运行状态写回 settings 表。"""
    try:
        SettingsModel.set(_MONITOR_STATE_KEY, json.dumps(
            {k: _monitor_state[k] for k in
             ("last_scan", "last_total", "last_violations",
              "canceled_total", "last_canceled", "paused_reason")},
            ensure_ascii=False))
    except Exception:
        logger.warning("保存违规监控状态失败", exc_info=True)


_load_monitor_state()


def monitor_config() -> Dict[str, Any]:
    """从 settings 读监控开关与间隔。"""
    enabled = (SettingsModel.get("violation_autoclean", "1") or "1").strip().lower()
    enabled = enabled not in ("0", "false", "no", "off")
    try:
        interval = int(SettingsModel.get("violation_monitor_interval", "") or DEFAULT_INTERVAL)
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL
    interval = max(MIN_INTERVAL, interval)
    return {"enabled": enabled, "interval": interval}


def set_monitor_config(enabled: Optional[bool] = None, interval: Optional[int] = None):
    if enabled is not None:
        SettingsModel.set("violation_autoclean", "1" if enabled else "0")
        _monitor_state["enabled"] = bool(enabled)
    if interval is not None:
        interval = max(MIN_INTERVAL, int(interval))
        SettingsModel.set("violation_monitor_interval", str(interval))
        _monitor_state["interval"] = interval


def monitor_status() -> Dict[str, Any]:
    cfg = monitor_config()
    # 自动取消总闸状态：显式设置优先，其次跟随 115 限制熔断
    raw = (SettingsModel.get("auto_cancel_shares") or "").strip().lower()
    auto_cancel_on = raw in ("1", "true", "yes", "on")
    auto_cancel_off = raw in ("0", "false", "no", "off")
    allowed, reason = _auto_cancel_gate()
    return {**_monitor_state, "enabled": cfg["enabled"], "interval": cfg["interval"],
            "auto_cancel": auto_cancel_on if auto_cancel_off else allowed,
            "auto_cancel_explicit": auto_cancel_on or auto_cancel_off,
            "auto_cancel_reason": reason}


async def run_violation_scan(client: Optional[P115Client] = None,
                             cancel: Optional[bool] = None) -> Dict[str, Any]:
    """扫全量历史分享 → 违规的自动取消。

    :param cancel: True=真取消；None=按监控开关决定；False=只扫不取消。
    """
    if client is None:
        from task_service import task_service
        client = task_service.client
    if not client:
        return {"success": False, "message": "未登录 115 账号"}

    cfg = monitor_config()
    should_cancel = cfg["enabled"] if cancel is None else bool(cancel)

    try:
        # 全量分享列表是同步翻页 httpx（每页 100 条），必须离开事件循环
        scan = await asyncio.to_thread(scan_shares, client)
    except Exception as e:
        logger.exception("违规监控扫描失败")
        _monitor_state["error"] = str(e)
        return {"success": False, "message": f"扫描失败: {e}"}

    targets = scan["violations"]
    canceled: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    paused_reason = ""

    # 自动取消总闸：限制期或用户关掉时，只扫描报告，不真取消
    allowed, blocked_reason = _auto_cancel_gate()
    if not allowed:
        paused_reason = blocked_reason
        logger.warning("[违规监控] 已暂停自动取消分享：%s", blocked_reason)
    elif should_cancel and targets:
        for idx, s in enumerate(targets):
            code = s.get("share_code")
            title = s.get("share_title")
            try:
                r = await asyncio.to_thread(client.cancel_share, code)
                if r.get("state"):
                    canceled.append({"share_code": code, "share_title": title})
                    logger.info(f"[违规监控] 已自动取消分享 {code} ({title})")
                    # 回写违规记忆：snap 取 sha/指纹再入库，同样是同步 115 调用
                    await asyncio.to_thread(_remember_violation, client, code, title)
                else:
                    failed.append({"share_code": code, "error": r.get("error") or str(r)})
            except Exception as e:
                failed.append({"share_code": code, "error": str(e)})
                logger.exception(f"[违规监控] 取消分享异常 {code}: {e}")
            if idx < len(targets) - 1:
                await asyncio.sleep(CANCEL_INTERVAL)

    _monitor_state.update({
        "last_scan": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_total": scan["total"],
        "last_violations": len(targets),
        "canceled_total": _monitor_state.get("canceled_total", 0) + len(canceled),
        "last_canceled": canceled[-20:],
        "running": False,
        "error": "",
        "paused_reason": paused_reason,
    })
    _save_monitor_state()
    return {
        "success": True,
        "total": scan["total"],
        "violations": len(targets),
        "violation_list": [{
            "share_code": s.get("share_code"),
            "share_title": s.get("share_title"),
            "share_state": s.get("share_state"),
            "have_vio_file": s.get("have_vio_file"),
        } for s in targets],
        "protected_skipped": [{
            "share_code": s.get("share_code"),
            "share_title": s.get("share_title"),
            "have_vio_file": s.get("have_vio_file"),
        } for s in (scan.get("protected_skipped") or [])],
        "canceled": canceled,
        "failed": failed,
        "auto_canceled": should_cancel and not paused_reason,
        "paused": bool(paused_reason),
        "paused_reason": paused_reason,
        "state_counts": scan["state_counts"],
    }

