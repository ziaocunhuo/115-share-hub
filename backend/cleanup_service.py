"""模块 C：清理账号里违规的历史分享。

扫描「我的分享」全量列表（slist），筛选违规分享，逐条取消（updateshare action=cancel）。

判定依据（2026-11 实测，与 APP「链接分享」页标红「违规」一致）：
  share_state = 6    分享本身被官方封禁失效 → 清理
  have_vio_file = 1  内含违规文件（APP 标红「违规」），分享本身仍正常 → 也清理
  share_state = 7    已过期 → 默认不清理，extra_states=[7] 可连它一起取消
"""
import asyncio
import logging
import time
from typing import Dict, Any, List, Optional

from p115_client import P115Client
from database import TaskModel, ShareLinkModel, file_fingerprint

logger = logging.getLogger(__name__)

# 分享本身失效的状态码（官方封禁，链接打不开）
VIOLATION_STATES = {6}
# APP 里标红「违规」的另一依据：内含违规文件（have_vio_file=1）。
# 这类分享 share_state 仍为 1（正常）但内容已被标记违规，默认一并清理。
CLEAN_HAVE_VIO_FILE = True
# 防风控：每条取消之间的间隔（秒）
CANCEL_INTERVAL = float(__import__("os").getenv("CLEANUP_CANCEL_INTERVAL", "2"))


def _is_violation(s: Dict[str, Any], target_states: set, include_vio_file: bool) -> bool:
    st = int(s.get("share_state") or 0)
    if st in target_states:
        return True
    if include_vio_file and int(s.get("have_vio_file") or 0) == 1:
        return True
    return False


def scan_shares(client: P115Client, target_states: Optional[set] = None,
                include_vio_file: bool = CLEAN_HAVE_VIO_FILE) -> Dict[str, Any]:
    """扫描全部历史分享，返回按状态分组的统计与违规明细。"""
    all_shares = client.list_all_my_shares()
    by_state: Dict[int, List[Dict[str, Any]]] = {}
    for s in all_shares:
        st = int(s.get("share_state") or 0)
        by_state.setdefault(st, []).append(s)
    ts = target_states if target_states is not None else set(VIOLATION_STATES)
    violations = [s for s in all_shares if _is_violation(s, ts, include_vio_file)]
    return {
        "total": len(all_shares),
        "all": all_shares,
        "state_counts": {k: len(v) for k, v in by_state.items()},
        "vio_file_count": sum(1 for s in all_shares if int(s.get("have_vio_file") or 0) == 1),
        "violations": violations,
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

    TaskModel.update(task_id, total=len(targets), progress=0,
                     message=f"扫描完成：共 {scan['total']} 条，待清理 {len(targets)} 条"
                             f"（状态 {sorted(target_states)} 或内含违规文件 have_vio_file=1）")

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
                         message=f"预演完成：将取消 {len(targets)} 条违规分享（含 {scan['vio_file_count']} 条内含违规文件，未实际执行）",
                         result=_json({"dry_run": True, "to_cancel": preview,
                                       "state_counts": scan["state_counts"],
                                       "vio_file_count": scan["vio_file_count"]}))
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
