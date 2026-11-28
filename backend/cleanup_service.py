"""模块 C：清理账号里违规的历史分享。

扫描「我的分享」全量列表（slist），筛选违规分享（share_state=6），
逐条取消（updateshare action=cancel）。

判定依据（2026-11 实测）：
  share_state = 1 正常，6 违规，7 已过期
  have_vio_file = 1 仅表示「内含违规文件」，分享本身仍正常，**不清理**。
"""
import asyncio
import logging
import time
from typing import Dict, Any, List, Optional

from p115_client import P115Client
from database import TaskModel

logger = logging.getLogger(__name__)

# 违规状态码
VIOLATION_STATES = {6}
# 防风控：每条取消之间的间隔（秒）
CANCEL_INTERVAL = float(__import__("os").getenv("CLEANUP_CANCEL_INTERVAL", "2"))


def scan_shares(client: P115Client) -> Dict[str, Any]:
    """扫描全部历史分享，返回按状态分组的统计与明细。"""
    all_shares = client.list_all_my_shares()
    by_state: Dict[int, List[Dict[str, Any]]] = {}
    for s in all_shares:
        st = int(s.get("share_state") or 0)
        by_state.setdefault(st, []).append(s)
    violations = [s for s in all_shares if int(s.get("share_state") or 0) in VIOLATION_STATES]
    return {
        "total": len(all_shares),
        "all": all_shares,
        "state_counts": {k: len(v) for k, v in by_state.items()},
        "violations": violations,
    }


def _all_from_scan(scan: Dict[str, Any]) -> List[Dict[str, Any]]:
    return scan.get("all") or []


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

    scan = scan_shares(client)
    all_shares = scan["violations"]  # 仅违规的，scan 已只取 VIOLATION_STATES
    # extra_states 里的其他状态（如 7 已过期）：从已扫描结果里取，避免重复请求
    extra = [s for s in _all_from_scan(scan)
             if int(s.get("share_state") or 0) in (target_states - VIOLATION_STATES)]
    targets = all_shares + extra

    TaskModel.update(task_id, total=len(targets), progress=0,
                     message=f"扫描完成：共 {scan['total']} 条，待清理 {len(targets)} 条（状态 {sorted(target_states)}）")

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
                         message=f"预演完成：将取消 {len(targets)} 条违规/过期分享（未实际执行）",
                         result=_json({"dry_run": True, "to_cancel": preview,
                                       "state_counts": scan["state_counts"]}))
        return

    success, fail = 0, 0
    for idx, s in enumerate(targets):
        code = s.get("share_code")
        title = s.get("share_title")
        try:
            r = client.cancel_share(code)
            if r.get("state"):
                success += 1
                logger.info(f"已取消分享 {code} ({title})")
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
