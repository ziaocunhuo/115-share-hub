"""
STRM 失效巡检（只针对「不转存」入库的 STRM）。

不转存模式下，STRM 播放依赖**别人的分享**：分享被删 / 被取消 / 目标文件被移走，
STRM 就播不了了。巡检按周期做两件事：

  1. 找出 status='linked' 的记录（这些是没有 saved_file_id、直指来源分享的条目）
  2. 轻量探活：get_share_info 看分享是否还在 → 再试一次取直链确认文件还在
  3. 失效 → 盘搜同名作品 → 找到仍有效、且含同一集的分享 → 建新记录 + 重生成 STRM
     + 媒体库改指新链接（STRM 文件名保持不变，Emby/Jellyfin 侧无感）

不做的事：不转存、不改文件名、不删除已失效的旧记录（留作审计）。
"""
import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from database import MediaModel, SettingsModel, ShareLinkModel
import pansou_service
import play_service

logger = logging.getLogger(__name__)

MAX_PROBE_PER_RUN = 20         # 一轮最多探活多少条（每条 1~2 次 115 请求）
MAX_REPAIR_PER_RUN = 3         # 一轮最多修多少条（每条要盘搜 + 探查分享）
MAX_CANDIDATES = 8             # 每条修复最多试几个盘搜候选
DEFAULT_INTERVAL = 3600        # 默认每 1 小时巡检一次
MIN_INTERVAL = 600


def _task_service():
    from task_service import task_service
    return task_service


def probe_enabled() -> bool:
    v = (SettingsModel.get("strm_probe_enabled") or "").strip().lower()
    return v not in ("0", "false", "no", "off")


def probe_interval() -> int:
    try:
        v = int(SettingsModel.get("strm_probe_interval") or DEFAULT_INTERVAL)
    except (TypeError, ValueError):
        v = DEFAULT_INTERVAL
    return max(MIN_INTERVAL, v)


def _linked_rows() -> List[Dict[str, Any]]:
    """需要探活的记录：直接指向来源分享的（没有自己的网盘文件）。"""
    rows = ShareLinkModel.list_all(status="linked", limit=5000)
    return [r for r in rows if not (r.get("saved_file_id") or "").strip()
            and (r.get("share_code") or "").strip()]


def _probe_one(client, row: Dict[str, Any]) -> Tuple[bool, str]:
    """探活一条：分享还在且目标文件能取到直链 → True。失败返回 (False, 原因)。"""
    share_code = (row.get("share_code") or "").strip()
    receive_code = row.get("receive_code") or ""
    if not share_code:
        return False, "缺来源分享码"
    try:
        snap = client.get_share_info(share_code, receive_code)
    except Exception as e:
        return False, f"分享信息获取失败: {e}"
    if not snap.get("state"):
        return False, str(snap.get("message") or "分享已失效")
    try:
        play_service._share_direct_url(
            client, share_code, receive_code,
            row.get("file_name") or "", loose=True)
        return True, ""
    except Exception as e:
        return False, str(e)[:120]


def _ep_key(name: str) -> Optional[str]:
    return play_service._ep_key(name or "")


_MULTI_EP_RE = None


def _note_range(note: str) -> Tuple[int, int]:
    """从盘搜标题里取「覆盖的集号区间」，如 '1-191集' → (1,191)，'更191集' → (191,191)。

    取不到返回 (0, 0)。用于把「大概率含目标集」的候选排到前面，避免被
    MAX_CANDIDATES 截断——盘搜按更新时间排序，最新的单集分享总把老集挤下去。
    """
    global _MULTI_EP_RE
    if _MULTI_EP_RE is None:
        import re
        _MULTI_EP_RE = re.compile(
            r"(\d{1,4})\s*[-－~～到]\s*(\d{1,4})\s*[集话話]"          # 1-191集
            r"|[更更新至到]\s*(\d{1,4})\s*[集话話]"                    # 更191集 / 更新至191集
            r"|[Ss](\d{1,2})\s*[Ee](\d{1,4})"                          # S01E191
            r"|第\s*(\d{1,4})\s*[集话話]")                             # 第191集
    n = (note or "")
    if not n:
        return 0, 0
    for m in _MULTI_EP_RE.finditer(n):
        if m.group(1) and m.group(2):
            lo, hi = int(m.group(1)), int(m.group(2))
            return (lo, hi) if lo <= hi else (hi, lo)
        v = m.group(3) or m.group(5) or m.group(6)
        if v:
            return int(v), int(v)
    return 0, 0


def _rank_candidates(items: List[Dict[str, Any]],
                     media: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把「标题里就写明覆盖目标集」的候选排前面，其它保持盘搜原序。"""
    try:
        want = int((media or {}).get("episode") or 0)
    except (TypeError, ValueError):
        want = 0
    if not want:
        return list(items)
    hit: List[Dict[str, Any]] = []
    rest: List[Dict[str, Any]] = []
    for it in items:
        lo, hi = _note_range(it.get("note") or "")
        if lo and lo <= want <= hi:
            hit.append(it)
        else:
            rest.append(it)
    return hit + rest


def _pick_episode_file(files: List[Dict[str, Any]],
                       media: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """在候选分享的视频里挑出「同一集」的那个文件。

    优先按季集号精确匹配（S01E05 == S1E5）；没有季集号时按去噪标题匹配。
    """
    videos = [f for f in files if f.get("name")]
    if not videos:
        return None
    if not media:
        return videos[0]
    try:
        season = int(media.get("season") or 0)
        episode = int(media.get("episode") or 0)
    except (TypeError, ValueError):
        season, episode = 0, 0
    if episode:
        want_s = f"s{season}e{episode}"
        want_e = f"e{episode}"
        for f in videos:
            if _ep_key(f["name"]) == want_s:
                return f
        if not season:
            for f in videos:
                if _ep_key(f["name"]) == want_e:
                    return f
        # 文件名没带集号 → 按标题匹配（单集分享常见）
        title = (media.get("name") or "").strip()
        if title:
            base = play_service._norm_name(title)
            for f in videos:
                if base and base in play_service._norm_name(f["name"]):
                    if _ep_key(f["name"]) in (None, want_e, want_s):
                        return f
        return None
    # 电影：按标题匹配，匹配不上取第一个
    title = (media.get("name") or "").strip()
    if title:
        base = play_service._norm_name(title)
        for f in videos:
            if base and base in play_service._norm_name(f["name"]):
                return f
    return videos[0]


def _noise_key(name: str) -> str:
    """去掉画质/季集号/年份等噪声，只留作品主词，用于「这个文件是不是同一部作品」。"""
    import re
    n = play_service._norm_name(name or "")
    n = re.sub(r"[Ss]\d{1,2}[Ee]\d{1,4}", "", n)
    n = re.sub(r"第\s*\d{1,4}\s*[集话話]", "", n)
    n = re.sub(r"(19|20)\d{2}", "", n)
    n = re.sub(r"\d+", "", n)
    return n


def _share_covers_episode(files: List[Dict[str, Any]],
                          media: Dict[str, Any],
                          episode: int) -> bool:
    """看这个分享的**实际文件**里有没有目标集。

    为什么不只信盘搜标题：标题常写着「1-191集」，实际只装了前 60 集。
    只看得到真实文件列表的集号；文件名都不带集号（单文件/整包）时按标题兜底。
    """
    if not files:
        return False
    keys = [_ep_key(f.get("name") or "") for f in files]
    keyed = [k for k in keys if k]
    if keyed:
        want_s = f"s{int(media.get('season') or 0)}e{episode}"
        want_e = f"e{episode}"
        return want_s in keyed or want_e in keyed
    # 一个能解析集号的文件都没有 → 单文件/整包分享，交给标题匹配判断
    title = play_service._norm_name(media.get("name") or "")
    if not title:
        return False
    for f in files:
        if title and title in play_service._norm_name(f.get("name") or ""):
            return True
    return False


async def _repair_one(client, cfg: Dict[str, Any],
                      row: Dict[str, Any]) -> Dict[str, Any]:
    """为一条失效记录找替代分享并重建 STRM。返回 {ok, message}。"""
    ts = _task_service()
    media = None
    try:
        media = MediaModel.find_by_source_link(int(row["id"]))
    except Exception:
        media = None
    title = (media or {}).get("name") or ""
    if not title:
        # 媒体库里找不到（被删了）→ 无法确定作品，只能放弃
        return {"ok": False, "message": "媒体库条目已不存在，跳过修复"}

    api_base = cfg.get("api_base") or pansou_service.DEFAULT_API_BASE
    try:
        raw = await asyncio.to_thread(pansou_service.search, title,
                                      api_base=api_base, cfg=cfg,
                                      limit=pansou_service.MAX_LIMIT)
    except Exception as e:
        return {"ok": False, "message": f"盘搜失败: {e}"}
    items = pansou_service.filter_results(raw, cfg)
    if not items:
        return {"ok": False, "message": "盘搜没有可用候选"}
    items = _rank_candidates(items, media)

    old_code = (row.get("share_code") or "").strip()
    tried = 0
    for it in items[:max(1, MAX_CANDIDATES * 2)]:
        if tried >= MAX_CANDIDATES:
            break
        code = (it.get("share_code") or "").strip()
        if not code or code == old_code:
            continue
        tried += 1
        rc = it.get("receive_code")
        try:
            snap = await asyncio.to_thread(client.get_share_info, code, rc)
        except Exception:
            continue
        if not snap.get("state"):
            continue
        try:
            files = await ts._pansou_probe_files(code, rc)
        except Exception:
            continue
        hit = _pick_episode_file(files, media)
        if not hit:
            continue
        # 标题写着「更191集」不代表真有：按实际文件列表再校一遍
        try:
            want_ep = int(media.get("episode") or 0)
        except (TypeError, ValueError):
            want_ep = 0
        if want_ep and not _share_covers_episode(files, media, want_ep):
            logger.info("巡检修复跳过 %s：实际文件里没有 E%s", code, want_ep)
            continue

        # 关键验证：分享「还在」不等于「能取到直链」——分享者可以禁用直链，
        # 115 会回 errno=4100018「链接已过期」。取不到就换下一个候选，
        # 否则会重建出一个仍然播不了的 STRM（对着坏源白白宣告修复成功）。
        try:
            await asyncio.to_thread(
                play_service._share_direct_url, client, code, rc or "",
                hit["name"], loose=True)
        except Exception:
            continue
        await asyncio.sleep(0.5)

        # 新记录：直指这个分享（status=linked，无 saved_file_id）
        from database import file_fingerprint
        fname = hit["name"]
        size = int(hit.get("size") or 0)
        try:
            new_id = ShareLinkModel.create(
                original_link=str(it.get("url") or ""), share_code=code,
                receive_code=rc, file_name=fname, file_size=size,
                file_fp=file_fingerprint(fname, size),
                notes="STRM失效巡检")
            ShareLinkModel.update(new_id, status="linked")
        except Exception as e:
            return {"ok": False, "message": f"建记录失败: {e}"}

        # STRM 文件名沿用媒体库里那条（Emby 侧文件名不变）
        strm_stem = Path((media or {}).get("strm_name") or fname).stem
        info = {
            "title": media.get("name") or title,
            "category": media.get("category") or "movie",
            "year": media.get("year"),
            "season": media.get("season"),
            "episode": media.get("episode"),
            "quality": media.get("quality") or "",
            "tmdb_id": media.get("tmdb_id") or "",
            "poster_url": media.get("poster_url") or "",
            "overview": media.get("overview") or "",
            "rating": media.get("rating") or 0,
        }
        await asyncio.to_thread(
            ts._generate_strm, new_id, "", fname, info,
            version=int((media or {}).get("version") or 1),
            quality=info["quality"], file_size=size,
            strm_base_name=strm_stem, force_redirect=True)
        new_row = ShareLinkModel.get(new_id) or {}
        if not new_row.get("strm_path"):
            return {"ok": False, "message": "新 STRM 生成失败"}
        # 旧记录标记失效，避免下一轮又修一遍
        try:
            ShareLinkModel.update(int(row["id"]), status="dead")
        except Exception:
            logger.exception("标记失效记录失败: %s", row.get("id"))
        return {"ok": True, "message": f"已换源 {code} / {fname}",
                "share_code": code, "file_name": fname}
    return {"ok": False, "message": f"试了 {tried} 个候选，都没有同一集"}


async def run_probe(limit_probe: int = MAX_PROBE_PER_RUN,
                    limit_repair: int = MAX_REPAIR_PER_RUN) -> Dict[str, Any]:
    """跑一轮巡检：探活 → 失效的换源重建。"""
    out: Dict[str, Any] = {"checked": 0, "alive": 0, "dead": 0,
                           "repaired": 0, "failed": 0, "messages": []}
    if not probe_enabled():
        out["messages"].append("巡检已关闭（设置里开启后恢复）")
        return out
    ts = _task_service()
    client = ts._client_or_none()
    if not client:
        out["messages"].append("115 未登录")
        return out

    from task_service import _pansou_scan_lock as _lock
    if not _lock.acquire(blocking=False):
        out["messages"].append("已有盘搜/追剧任务在运行，本轮跳过")
        return out
    try:
        rows = _linked_rows()
        if not rows:
            return out
        cfg = pansou_service.load_config()
        for row in rows[:max(1, limit_probe)]:
            out["checked"] += 1
            # _probe_one 是同步 115/取链调用（各 30 秒超时），必须离开事件循环
            ok, why = await asyncio.to_thread(_probe_one, client, row)
            if ok:
                out["alive"] += 1
                await asyncio.sleep(1.0)
                continue
            out["dead"] += 1
            out["messages"].append(
                f"失效 #{row['id']} {row.get('file_name') or ''}: {why}")
            if out["repaired"] >= limit_repair:
                continue
            r = await _repair_one(client, cfg, row)
            if r.get("ok"):
                out["repaired"] += 1
                out["messages"].append(f"已修复 #{row['id']}: {r.get('message')}")
            else:
                out["failed"] += 1
                out["messages"].append(f"修复失败 #{row['id']}: {r.get('message')}")
            await asyncio.sleep(2.0)
    finally:
        _lock.release()
    return out
