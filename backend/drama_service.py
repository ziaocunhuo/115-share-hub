"""
追剧日历 —— 到官方更新日期自动去盘搜找资源、转存最新一集。

设计要点：
- **进度以媒体库为准**：`current_episode` 每次检查都从 `MediaModel.list_by_work(tmdb_id)` 重算，
  不靠「上次找到第几集」这类易漂移的记忆。
- **转存复用盘搜链路**：直接调 `task_service.process_pansou_share(..., ignore_done=True)`，
  它内部的 `_pansou_plan` 会比对媒体库（库里已有且无更优版本 → 返回「跳过」），
  所以「没更新就跳过」是天然语义，不需要另写一套比对。
- **绕开分享级去重**：盘搜监控按 `share_code + notes LIKE '盘搜自动监控%'` 判「已处理过」，
  同一分享后续更新了新集就永远挖不到。追剧传 `ignore_done=True` 跳过这道闸。
- **更新日期**：优先 TMDB 每集 air_date；TMDB 没数据时用手填的「每周几更新」兜底
  （中文年番 TMDB 常常滞后）。
- **节流**：与盘搜扫描共用 `task_service._pansou_scan_lock`，两路不会同时打 115。
"""
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from database import AiChatMessageModel, DramaModel, MediaModel, SettingsModel
import pansou_service
import tmdb_service

logger = logging.getLogger(__name__)

CHECK_WAIT_SECONDS = 6 * 3600      # 非更新日：每 6 小时看一眼（也用于「TMDB 没有后续集」的兜底）
CHECK_RETRY_SECONDS = 1800         # 已到更新日但没挖到：每 30 分钟重试
MAX_SHARES_PER_CHECK = 3           # 一次检查最多处理几条盘搜分享（防 115 风控）
DEFAULT_UPDATE_TIME = "20:00"

# 新集入库通知总开关（settings 表；默认开）
K_NOTIFY = "drama_notify"
NOTIFY_SESSION = "web:default"     # 与 QQ 共用同一个 AI 会话，Web 聊天页轮询即可看到

STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_COMPLETED = "completed"
STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_COMPLETED)

STATUS_LABELS = {
    STATUS_ACTIVE: "追更中",
    STATUS_PAUSED: "已暂停",
    STATUS_COMPLETED: "已完结",
}

WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

_TS_FMT = "%Y-%m-%d %H:%M:%S"


def _task_service():
    from task_service import task_service
    return task_service


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now()


def _parse_ts(text: Optional[str]) -> Optional[datetime]:
    t = (text or "").strip()
    if not t:
        return None
    for fmt in (_TS_FMT, "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, fmt)
        except ValueError:
            continue
    return None


def _fmt_ts(dt: datetime) -> str:
    return dt.strftime(_TS_FMT)


def _parse_date(text: Optional[str]) -> Optional[datetime]:
    t = (text or "").strip()[:10]
    if not t:
        return None
    try:
        return datetime.strptime(t, "%Y-%m-%d")
    except ValueError:
        return None


def _update_time_of(follow: Dict[str, Any]) -> Tuple[int, int]:
    raw = (follow.get("update_time") or DEFAULT_UPDATE_TIME).strip()
    try:
        hh, mm = raw.split(":")
        return max(0, min(23, int(hh))), max(0, min(59, int(mm)))
    except (ValueError, AttributeError):
        hh, mm = DEFAULT_UPDATE_TIME.split(":")
        return int(hh), int(mm)


def _on_date_at(day: datetime, follow: Dict[str, Any]) -> datetime:
    hh, mm = _update_time_of(follow)
    return day.replace(hour=hh, minute=mm, second=0, microsecond=0)


# ---------------------------------------------------------------------------
# 进度 / 下次检查时间
# ---------------------------------------------------------------------------

def _sync_progress(follow: Dict[str, Any]) -> int:
    """从媒体库重算已入库的最新集号，并写回追剧记录。"""
    season = int(follow.get("season") or 1)
    rows: List[Dict[str, Any]] = []
    if follow.get("tmdb_id"):
        rows = MediaModel.list_by_work(tmdb_id=str(follow["tmdb_id"]))
    if not rows and follow.get("title"):
        rows = MediaModel.list_by_work(name=follow["title"])
    latest = 0
    for r in rows:
        try:
            r_season = int(r.get("season") or 1)
        except (TypeError, ValueError):
            r_season = 1
        if r_season != season:
            continue
        try:
            ep = int(r.get("episode") or 0)
        except (TypeError, ValueError):
            ep = 0
        if ep > latest:
            latest = ep
    DramaModel.update(follow["id"], current_episode=latest)
    follow["current_episode"] = latest
    return latest


def _parse_air_dates(air_dates: List[Dict[str, Any]]) -> List[Tuple[int, datetime, str]]:
    """air_dates 规整成 [(集号, 播出日 datetime, 原始日期文本)]，丢掉无日期/无集号的项。"""
    out: List[Tuple[int, datetime, str]] = []
    for e in air_dates or []:
        d = _parse_date(e.get("air_date"))
        try:
            ep = int(e.get("episode") or 0)
        except (TypeError, ValueError):
            ep = 0
        if d and ep > 0:
            out.append((ep, d, str(e.get("air_date"))[:10]))
    return out


def _next_check_at(follow: Dict[str, Any],
                   air_dates: List[Dict[str, Any]]) -> Tuple[str, Optional[str]]:
    """算下次检查时间。返回 (next_check_at 文本, next_air_date 文本或 None)。

    优先级：
      ① TMDB 有「已播出但库里还没有」的集 → 落后补档，按最近一集距今多久定节奏：
           还没到今天的 update_time → 排到今天 update_time
           距今 < 6h（刚播，资源可能还在传）→ 30 分钟后重试
           更久（老剧补档 / 程序停摆）→ CHECK_WAIT_SECONDS 后再补
      ② TMDB 有未来集 → 排到最近一集的 air_date 的 update_time
      ③ 没 TMDB 数据但填了 update_weekday → 下一个该周几的 update_time
      ④ 都没有 → now + CHECK_WAIT_SECONDS
    """
    now = _now()
    cur = int(follow.get("current_episode") or 0)
    dated = _parse_air_dates(air_dates)
    today = now.date()

    aired = [x for x in dated if x[1].date() <= today]
    if aired:
        ep, day, day_text = max(aired, key=lambda x: (x[0], x[1]))
        if ep > cur:
            at = _on_date_at(day, follow)
            if at > now:
                # 今天更新但还没到检查时刻
                return _fmt_ts(at), day_text
            if day.date() == today:
                # 今天就是更新日 → 保持 30 分钟高频重试（新集常晚于播出时刻上线）
                return _fmt_ts(now + timedelta(seconds=CHECK_RETRY_SECONDS)), day_text
            # 更早的集（老剧补档 / 程序停摆）→ 6 小时慢补，别打爆盘搜与 115
            return _fmt_ts(now + timedelta(seconds=CHECK_WAIT_SECONDS)), day_text

    future = [x for x in dated if x[1].date() > today]
    if future:
        _ep, day, day_text = min(future, key=lambda x: (x[1], x[0]))
        return _fmt_ts(_on_date_at(day, follow)), day_text

    weekday = follow.get("update_weekday")
    try:
        wd = int(weekday) if weekday not in (None, "") else 0
    except (TypeError, ValueError):
        wd = 0
    if 1 <= wd <= 7:
        at = _on_date_at(now, follow)
        delta = (wd - now.isoweekday()) % 7
        at = at + timedelta(days=delta)
        if at <= now:
            at = at + timedelta(days=7)
        return _fmt_ts(at), None

    return _fmt_ts(now + timedelta(seconds=CHECK_WAIT_SECONDS)), None


def refresh_air_dates(follow: Dict[str, Any]) -> Dict[str, Any]:
    """重拉 TMDB 播出日期并重算下次检查时间。"""
    air_dates: List[Dict[str, Any]] = []
    if follow.get("tmdb_id"):
        try:
            air_dates = asyncio.run(tmdb_service.get_tv_season_air_dates(
                follow["tmdb_id"], follow.get("season") or 1))
        except RuntimeError:
            # 已在事件循环里 → 交给调用方用 async 版本
            air_dates = []
        except Exception:
            logger.exception("重拉播出日期失败 drama=%s", follow.get("id"))
    next_check, next_air = _next_check_at(follow, air_dates)
    DramaModel.update(follow["id"], next_check_at=next_check,
                      next_air_date=next_air)
    follow["next_check_at"] = next_check
    follow["next_air_date"] = next_air
    return {"air_dates": air_dates, "next_check_at": next_check,
            "next_air_date": next_air}


async def async_refresh_air_dates(follow: Dict[str, Any]) -> Dict[str, Any]:
    """异步版：拿 TMDB 播出日期 + 重算下次检查时间（在事件循环内调用）。"""
    air_dates: List[Dict[str, Any]] = []
    if follow.get("tmdb_id"):
        try:
            air_dates = await tmdb_service.get_tv_season_air_dates(
                follow["tmdb_id"], follow.get("season") or 1)
        except Exception:
            logger.exception("重拉播出日期失败 drama=%s", follow.get("id"))
    next_check, next_air = _next_check_at(follow, air_dates)
    DramaModel.update(follow["id"], next_check_at=next_check, next_air_date=next_air)
    follow["next_check_at"] = next_check
    follow["next_air_date"] = next_air
    return {"air_dates": air_dates, "next_check_at": next_check,
            "next_air_date": next_air}


# ---------------------------------------------------------------------------
# 添加 / 列表
# ---------------------------------------------------------------------------

async def add_follow(title: str, season: int = 1, tmdb_id: str = "",
                     update_weekday: Optional[int] = None,
                     total_episodes: Optional[int] = None,
                     update_time: str = DEFAULT_UPDATE_TIME) -> Dict[str, Any]:
    """把作品加入追剧日历：TMDB 补全 → 从媒体库重算进度 → 算下次检查时间。"""
    t = (title or "").strip()
    if not t:
        raise ValueError("作品名不能为空")
    try:
        sn = max(1, int(season or 1))
    except (TypeError, ValueError):
        sn = 1
    wd: Optional[int] = None
    if update_weekday not in (None, ""):
        try:
            cand = int(update_weekday)
            if 1 <= cand <= 7:
                wd = cand
        except (TypeError, ValueError):
            wd = None
    total: Optional[int] = None
    if total_episodes not in (None, ""):
        try:
            cand = int(total_episodes)
            if cand > 0:
                total = cand
        except (TypeError, ValueError):
            total = None

    tmdb: Optional[Dict[str, Any]] = None
    if not tmdb_id:
        try:
            tmdb = await tmdb_service.scrape(t, category="tv")
        except Exception:
            logger.exception("追剧添加时 TMDB 识别失败: %s", t)
    info = tmdb or {}
    use_tmdb_id = str(tmdb_id or info.get("tmdb_id") or "").strip()
    # TMDB 不可达时的兜底：媒体库里同一作品已经刮削过，直接复用它的 tmdb_id/海报
    poster = info.get("poster_url") or None
    overview = info.get("overview") or None
    if not use_tmdb_id or not poster:
        try:
            for row in MediaModel.list_by_work(name=info.get("name") or t):
                if not use_tmdb_id and row.get("tmdb_id"):
                    use_tmdb_id = str(row["tmdb_id"])
                if not poster and row.get("poster_url"):
                    poster = row["poster_url"]
                if not overview and row.get("overview"):
                    overview = row["overview"]
                if use_tmdb_id and poster:
                    break
        except Exception:
            logger.exception("追剧添加时媒体库反查失败: %s", t)

    fid = DramaModel.create(
        tmdb_id=use_tmdb_id or None,
        title=info.get("name") or t,
        year=info.get("year"),
        season=sn,
        category="tv",
        poster_url=poster,
        overview=overview,
        update_weekday=wd,
        update_time=update_time or DEFAULT_UPDATE_TIME,
        total_episodes=total,
    )
    follow = DramaModel.get(fid) or {"id": fid, "title": t, "season": sn}
    follow["current_episode"] = _sync_progress(follow)
    await async_refresh_air_dates(follow)
    return decorate(follow)


def decorate(follow: Dict[str, Any]) -> Dict[str, Any]:
    """补前端直接可用的展示字段。"""
    f = dict(follow)
    cur = int(f.get("current_episode") or 0)
    total = f.get("total_episodes")
    season = int(f.get("season") or 1)
    parts = [f"S{season:02d}", f"已追到 E{cur:02d}" if cur else "还没有已入库的集"]
    if total:
        parts.append(f"共 {int(total)} 集")
    f["progress_text"] = " · ".join(parts)
    f["status_label"] = STATUS_LABELS.get(f.get("status") or STATUS_ACTIVE,
                                          f.get("status") or "")
    nxt = _parse_ts(f.get("next_check_at"))
    if nxt:
        wd_label = WEEKDAY_LABELS[nxt.isoweekday() - 1]
        f["next_text"] = f"{nxt.strftime('%m-%d %H:%M')}（{wd_label}）"
    else:
        f["next_text"] = "未排期"
    if f.get("next_air_date"):
        f["next_air_text"] = f"官方播出 {f['next_air_date']}"
    else:
        f["next_air_text"] = ""
    # 卡片上的「每周几更新」标签：手填优先，其次按 TMDB 下一次播出日反推
    wd_text = ""
    wd_raw = f.get("update_weekday")
    try:
        wd_int = int(wd_raw) if wd_raw not in (None, "") else 0
    except (TypeError, ValueError):
        wd_int = 0
    if 1 <= wd_int <= 7:
        wd_text = f"每周{WEEKDAY_LABELS[wd_int - 1][1]}更新"
    else:
        air_day = _parse_date(f.get("next_air_date"))
        if air_day:
            wd_text = f"每周{WEEKDAY_LABELS[air_day.isoweekday() - 1][1]}更新"
    f["weekday_text"] = wd_text
    return f


def list_follows(status: Optional[str] = None) -> List[Dict[str, Any]]:
    return [decorate(r) for r in DramaModel.list_all(status=status)]


# ---------------------------------------------------------------------------
# 补缺集（按媒体库现状，不依赖追剧记录）
# ---------------------------------------------------------------------------

# 分集作品的分类（与 MediaModel._WORK_KEY_SQL 保持一致）
_EPISODIC_CATEGORIES = ("tv", "variety", "anime", "cartoon", "doc")


def list_incomplete_works(max_works: int = 5,
                          title: Optional[str] = None) -> List[Dict[str, Any]]:
    """扫描媒体库分集作品，返回有缺集的作品清单（供「补齐缺失集数」用）。

    :param max_works: 最多返回几部（点名 title 时忽略）
    :param title: 点名某个作品时只查它，即使集号连续也返回（complete=True），
                  执行阶段会再跑一次盘搜确认有没有更新的集。
    返回 [{"title","tmdb_id","category","episodes","top","missing","complete"}]
    """
    rows = MediaModel.list_all(limit=100000)
    want = (title or "").strip().lower()
    works: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if (r.get("category") or "") not in _EPISODIC_CATEGORIES:
            continue
        name = (r.get("name") or "").strip()
        if want and want not in name.lower():
            continue
        try:
            ep = int(r.get("episode") or 0)
        except (TypeError, ValueError):
            ep = 0
        if ep <= 0:
            continue
        key = str(r.get("tmdb_id") or "") or ("name:" + name)
        w = works.setdefault(key, {
            "title": name, "tmdb_id": str(r.get("tmdb_id") or ""),
            "category": r.get("category"), "eps": set(),
        })
        w["eps"].add(ep)
    # 同名作品可能因刮削差异被拆成多个 tmdb_id（实测「两京十五日」有 203483
    # 和 1805761 两组，后者是没有集号的空壳）。按标题再合并一次，tmdb_id
    # 取「集数最多那组」的，否则补集传错 id 会把有效分享整组丢弃。
    merged: Dict[str, Dict[str, Any]] = {}
    for w in works.values():
        m = merged.get(w["title"])
        if m is None:
            merged[w["title"]] = w
            continue
        # 先比集数再合并：合并后前者永远「不更多」，tmdb_id 会取错
        if len(w["eps"]) > len(m["eps"]):
            m["tmdb_id"] = w["tmdb_id"]
        m["eps"].update(w["eps"])
    out: List[Dict[str, Any]] = []
    for w in merged.values():
        eps = sorted(w["eps"])
        top = eps[-1] if eps else 0
        ss = set(eps)
        missing = [i for i in range(1, top + 1) if i not in ss]
        out.append({"title": w["title"], "tmdb_id": w["tmdb_id"],
                    "category": w["category"], "episodes": eps,
                    "top": top, "missing": missing,
                    "complete": not missing})
    if title:
        return out
    out = [x for x in out if not x["complete"]]
    out.sort(key=lambda x: (-len(x["missing"]), x["title"]))
    return out[:max(1, int(max_works or 5))]


_COMPLETE_HINTS = ("全集", "合集", "完结", "完整版", "全剧")
# 盘搜标题里的「整包程度」分级（实测数据决定，不能只看有没有数字）：
#   tier 0 —— 明确整包：全集/合集/完结，或「1-191集」这种区间。实测
#             「凡人修仙传 1-191集」里真有 191 个视频。
#   tier 1 —— 更新至：真整包但可能缺前段，实测「更新至 121 集」里只有 38 个。
#   tier 2 —— 「更201集」：**不是整包**！实测就是一个 S01E201 单文件，
#             当成整包会把 201 排在最前，白挖一轮只加一集。
#   tier 3 —— 普通单集/无信息。
_PACK_TIER_RE = None


def _pack_tier(note: str) -> int:
    """标题的整包等级（越小越像整包），只用于候选排序。"""
    global _PACK_TIER_RE
    low = (note or "").lower()
    if any(h in low for h in _COMPLETE_HINTS):
        return 0
    if _PACK_TIER_RE is None:
        import re
        _PACK_TIER_RE = (
            re.compile(r"\d{1,4}\s*[-－~～]\s*\d{1,4}\s*[集话話期]"),  # 1-191集
            # 「更新至121集」「更新至第18集」「更新到第 5 话」
            re.compile(r"(更新至|更新到)\s*第?\s*\d{1,4}\s*[集话話]"),
            re.compile(r"更\s*第?\s*\d{1,4}\s*[集话話]"),              # 更201集（单集）
        )
    if _PACK_TIER_RE[0].search(low):
        return 0
    if _PACK_TIER_RE[1].search(low):
        return 1
    if _PACK_TIER_RE[2].search(low):
        return 2
    return 3


def _is_complete_pack(note: str) -> bool:
    """是否「含前段多集」的分享（tier 0/1）。tier 2 的「更N集」只是该集单文件。"""
    return _pack_tier(note) <= 1


def _pack_top_episode(note: str) -> int:
    """标题声称的集数上界（'更新至 124 集' → 124，'1-191集' → 191）。

    只用于候选排序，**不能当实际集数** —— 实测「更新至 121 集」的分享里
    只有 38 个视频，标题集号吹水很常见。
    """
    return _episode_in_note(note or "")


def _pick_fill_candidates(items: List[Dict[str, Any]],
                          title: str,
                          have_eps: Optional[set] = None,
                          want_eps: Optional[set] = None) -> List[Dict[str, Any]]:
    """补缺集候选：标题命中作品，按「能补到缺集」的可能性排序。

    排序（从前到后）：
      1. 全集/合集/全剧整包 —— 一个分享可能含全部缺集，优先拆；
      2. 标题集号属于缺失集 —— 直接命中缺的那集；
      3. 其余（集号越大越前；库里已有的旧集排最后）。

    以前是「全集优先 → 集号大优先」，缺集作品会被 E23/E22/E21 这些
    **库里已有**的分享占满 max_shares 名额，缺的 E04~E20 根本没轮上。

    :param want_eps: 用户点名的集号集合。给了就只把落在其中的单集分享
                     算作「命中」（否则 E198 这种没被点名的缺集分享会排在
                     E192 前面白占名额）。
    """
    toks = _title_tokens(title)
    if not toks:
        return []
    have = set(have_eps or ())
    want = {int(x) for x in (want_eps or ()) if str(x).strip().isdigit()}
    hits: List[Tuple[int, int, int, int, Dict[str, Any]]] = []
    seen_codes: set = set()
    for idx, it in enumerate(items):
        # 盘搜同一分享会重复出现（标题变体不同）——不去重会把 max_shares
        # 名额消耗在同一分享上，实测 6 条候选里只有 5 个不同 share_code。
        code = str(it.get("share_code") or "")
        if code and code in seen_codes:
            continue
        note = (it.get("note") or "").lower()
        if not any(tok in note for tok in toks):
            continue
        if code:
            seen_codes.add(code)
        tier = _pack_tier(note)
        ep = _episode_in_note(it.get("note") or "")
        if want:
            wanted = 1 if (ep and ep in want and ep not in have) else 0
        else:
            wanted = 1 if (ep and ep not in have) else 0
        # 排序键：tier 正序（0=整包最前）、wanted 降序（命中缺集在前）、
        # 集号降序（大集号在前）、原序。
        # 注意 tier 必须用正序 —— 之前写 -tier 升序，实际把 tier 3（普通
        # 单集）排到了最前，8 个名额全被「库里已有的集」占满，真正含缺集
        # 的分享（tier 2「更193集」）挤不进去，补集永远补不到。
        # 用户点名了集号（want）时反过来：先看真命中，再看整包——
        # 「全集 1-191 集」这种整包不含 192，优先它只会白占名额。
        if want:
            hits.append((0 if wanted else 1, tier, -ep, idx, it))
        else:
            hits.append((tier, -wanted, -ep, idx, it))
    hits.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    return [h[4] for h in hits]


async def fill_work(title: str, tmdb_id: str = "", season: int = 1,
                    max_shares: int = 8, force: bool = False,
                    episodes: Optional[Iterable[int]] = None) -> Dict[str, Any]:
    """为一部已在媒体库里的作品补缺集：盘搜 → 逐条处理 → 只补库里没有的集。

    与 check_follow 的区别：不依赖 drama_follows 记录、不做更新日排期，
    纯按媒体库现状判断（供 AI 助手「补齐缺失集数」一次性调用）。

    :param episodes: 只补这些集号（用户点名「补 192、193 集」时）。
                     只影响本次入库范围，不影响库里已有记录。
    """
    ts = _task_service()
    t = (title or "").strip()
    out: Dict[str, Any] = {"ok": False, "title": t, "before": 0, "after": 0,
                           "added": 0, "tried": 0, "episodes": [],
                           "new_episodes": [], "missing": [], "message": ""}
    if not t:
        out["message"] = "作品名为空。"
        return out
    client = ts._client_or_none()
    if not client:
        out["message"] = "115 未登录，无法补集。"
        return out
    if ts._own_share_transfer():
        from task_service import _receive_block_status
        blocked = _receive_block_status()
        if blocked:
            out["message"] = blocked
            return out

    def _eps_now() -> set:
        rows = MediaModel.list_by_work(tmdb_id=tmdb_id) if tmdb_id else []
        if not rows:
            rows = MediaModel.list_by_work(name=t)
        s = set()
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
                s.add(ep)
        return s

    eps = _eps_now()
    before = max(eps) if eps else 0
    out["before"] = before
    out["episodes"] = sorted(eps)

    # TMDB 已播出集数：用来判断「集号连续但其实还有后续集」（如狂飙 39 集完结）。
    # 只算 air_date <= 今天 的集 —— 凡人修仙传 S01 标了 211 集，但 203~211
    # 排在 2027 年，把未播的算进缺集会导致补集白跑几十条候选。
    import datetime as _dt
    today = _dt.date.today().isoformat()
    total: Optional[int] = None
    if tmdb_id:
        try:
            air = await tmdb_service.get_tv_season_air_dates(tmdb_id, season)
            aired = [int(e.get("episode") or 0) for e in air
                     if e.get("air_date") and e["air_date"] <= today]
            top = max(aired, default=0)
            if top > 0:
                total = top
        except Exception:
            logger.exception("补集读取 TMDB 集数失败: %s", t)
    # 盘搜标题里「集号」常写在 S01E02 / 更12集 里，但合集类标题可能完全不带
    # 集号 → 用 TMDB 总集数兜底（拿到 26 就能判断「1-26 全缺」）。
    out["total"] = total
    top_all = max(max(eps) if eps else 0, total or 0)
    out["missing"] = [i for i in range(1, top_all + 1) if i not in eps]

    # 用户点名要补的集（「补 192、193」）：只补这些，缺 198 也不动。
    req: Optional[set] = None
    if episodes:
        req = {int(x) for x in episodes if str(x).strip().isdigit()}
        if req:
            out["requested"] = sorted(req)
            out["missing"] = [x for x in out["missing"] if x in req]
            still = sorted(req - eps)
            if not still:
                out.update(ok=True, after=before,
                           message="指定的第 "
                                   + "、".join(str(x) for x in sorted(req))
                                   + " 集都已在媒体库里，无需补集。")
                return out

    if not force and eps and total and not out["missing"]:
        out.update(ok=True, after=before,
                   message=f"已入库 {len(eps)} 集，与 TMDB 的 {total} 集一致，无需补集。")
        return out

    from task_service import _pansou_scan_lock as _lock
    if not _lock.acquire(blocking=False):
        out["message"] = "已有盘搜扫描在运行，稍后重试。"
        return out
    tried = 0
    notes: List[str] = []
    aborted = ""
    try:
        cfg = pansou_service.load_config()
        api_base = cfg.get("api_base") or pansou_service.DEFAULT_API_BASE
        try:
            raw = await asyncio.to_thread(pansou_service.search, t, api_base=api_base,
                                          cfg=cfg, limit=pansou_service.MAX_LIMIT)
        except Exception as e:
            logger.exception("补集盘搜失败: %s", t)
            out["message"] = f"盘搜请求失败：{e}"
            return out
        items = _pick_fill_candidates(pansou_service.filter_results(raw, cfg), t, eps,
                                      want_eps=req)
        if not items:
            err = (pansou_service.get_status().get("error") or "").strip()
            out.update(ok=True, after=before,
                       message=f"盘搜没有「{t}」的可用资源" + (f"（{err}）" if err else ""))
            return out
        # 尝试上限随缺集数放大：中文剧一集一个分享很常见（古乐 1-4 各一条），
        # 缺 15 集只给 8 次名额就永远补不齐。整包分享通常 1 条吃下全部缺集，
        # 所以命中缺集后按剩余缺集数收敛，不会真跑满上限。
        shots = min(len(items), max(int(max_shares or 8), len(out["missing"]) + 2))
        # 目标作品的 TMDB id：补集只认识别成这部作品的分享，
        # 否则搜「狂飙」会把「F1：狂飙飞车」之类无关资源一起入库。
        expect_id = str(tmdb_id or "").strip()
        if not expect_id:
            rows0 = MediaModel.list_by_work(name=t) or []
            expect_id = str((rows0[0].get("tmdb_id") if rows0 else "") or "").strip()
        if not expect_id:
            # 库里全是无 tmdb_id 的记录 → 不过滤，总比整轮空转好
            logger.warning("补集缺少 tmdb_id，不做作品过滤: %s", t)
        # 是否还有缺集：有缺集时必须「补到缺的集」才算成功（否则整包/新集
        # 白挖一轮还是缺）；集号已连续时退化为「找更新的集」。
        want_missing = set(out["missing"])
        stop_early = False
        for it in items[:shots]:
            if tried >= shots or stop_early:
                break
            tried += 1
            try:
                r = await ts.process_pansou_share(it, cfg, dry_run=False,
                                                  ignore_done=True, no_transfer=True,
                                                  expect_tmdb_id=expect_id,
                                                  expect_title=t,
                                                  only_episodes=req,
                                                  no_replace=True)
            except Exception as e:
                logger.exception("补集处理分享失败 %s", it.get("share_code"))
                r = {"status": "失败", "detail": str(e), "added_count": 0}
            detail = str(r.get("detail") or "")
            if detail and ("限制本账号接收" in detail or "4200041" in detail):
                aborted = detail
                break
            if r.get("status") in ("新增", "替换") and int(r.get("added_count") or 0) > 0:
                notes.append(f"{r.get('status')} {int(r.get('added_count'))} 个"
                             f"（{(it.get('note') or '')[:40]}）")
                # 缺集全补齐了才停；还有缺的就继续试下一条（古乐风华录这种
                # 一集一个分享的，要连续处理 E04/E03/E02/E01 四条才补齐）。
                want_missing -= _eps_now()
                if not want_missing:
                    stop_early = True
            if ts_is_blocked(ts):
                break
            await asyncio.sleep(2)
    finally:
        _lock.release()

    after_eps = _eps_now()
    after = max(after_eps) if after_eps else before
    new_eps = sorted(after_eps - eps)
    out.update(ok=True, after=after, tried=tried,
               new_episodes=new_eps, added=len(new_eps))
    if aborted:
        out["message"] = aborted + f"；已补入 {len(new_eps)} 集后停止。"
    elif new_eps:
        shown = "、".join(str(x) for x in new_eps[:15]) + ("…" if len(new_eps) > 15 else "")
        out["message"] = f"新增入库 {len(new_eps)} 集（{shown}），现共 {len(after_eps)} 集。"
    elif notes:
        out["message"] = "没有补入新集，但发生了画质替换：" + "；".join(notes)
    else:
        still = sorted(set(out.get("missing") or []) - after_eps)
        if still:
            shown = "、".join(str(x) for x in still[:10]) + ("…" if len(still) > 10 else "")
            out["message"] = (f"检查了 {tried} 个候选分享，仍缺第 {shown} 集 —— "
                              "盘搜当前没有这些集的资源（不是入库失败，是源里搜不到）。")
        else:
            out["message"] = f"检查了 {tried} 个候选分享，没有可补入的新集。"
    return out


async def import_work(title: str, category: str = "", max_shares: int = 6,
                      force: bool = False) -> Dict[str, Any]:
    """把一部**媒体库里还没有**的作品从盘搜入库（新作品首入库）。

    与 fill_work 的区别：fill_work 只补「已有作品缺的集」，库里没有就直接返回
    before=0。用户说「入库 XX 这部动漫」时库里往往一条都没有，需要这个入口。

    流程：TMDB 识别拿身份 → 盘搜 → 候选排序（整包优先）→ 逐条
    process_pansou_share(no_transfer=True, expect_tmdb_id=...)。

    :param category: tmdb 分类提示（anime/cartoon/tv/movie），只用于 TMDB 检索偏好
    :param max_shares: 最多试几条候选分享（整包命中即停）
    """
    ts = _task_service()
    t = (title or "").strip()
    out: Dict[str, Any] = {"ok": False, "title": t, "imported": 0, "after": 0,
                           "tried": 0, "episodes": [], "tmdb_id": "",
                           "message": "", "already": False}
    if not t:
        out["message"] = "作品名为空。"
        return out
    client = ts._client_or_none()
    if not client:
        out["message"] = "115 未登录，无法入库。"
        return out
    if ts._own_share_transfer():
        from task_service import _receive_block_status
        blocked = _receive_block_status()
        if blocked:
            out["message"] = blocked
            return out

    # 1. TMDB 识别：身份（tmdb_id）是后续硬过滤的依据，认不出就不入库，
    #    否则盘搜关键词会把同名/衍生作品混进来（实测过「狂飙」→「F1：狂飙飞车」）
    scrape_cat = "movie" if (category or "") == "movie" else "tv"
    try:
        info = await tmdb_service.scrape(t, category=scrape_cat) or {}
    except Exception:
        logger.exception("新作品入库时 TMDB 识别失败: %s", t)
        info = {}
    tmdb_id = str(info.get("tmdb_id") or "").strip()
    if not tmdb_id:
        out["message"] = f"TMDB 没认出「{t}」，不敢直接入库（同名资源太多）。可换个准确片名再试。"
        return out
    out["tmdb_id"] = tmdb_id
    real_title = (info.get("name") or t).strip()

    def _eps_now() -> set:
        s = set()
        for r in MediaModel.list_by_work(tmdb_id=tmdb_id) or []:
            try:
                ep = int(r.get("episode") or 0)
            except (TypeError, ValueError):
                ep = 0
            if ep > 0:
                s.add(ep)
        return s

    eps = _eps_now()
    out["episodes"] = sorted(eps)
    out["already"] = bool(eps)
    if eps and not force:
        out.update(ok=True, imported=0, after=max(eps),
                   message=f"「{real_title}」已在媒体库（{len(eps)} 集）；要补缺集请说「补齐缺失集数」。")
        return out

    # TMDB 已播出集数 = 本次入库的目标。用户报「不可能就这点集数」就是因为
    # 旧逻辑拿够 3 集就 break，既不看 TMDB 也不看整包到底铺了多少集。
    import datetime as _dt
    today = _dt.date.today().isoformat()
    aired_total = 0
    try:
        air = await tmdb_service.get_tv_season_air_dates(tmdb_id, 1)
        aired = [int(e["episode"]) for e in air
                 if e.get("air_date") and e["air_date"] <= today
                 and str(e.get("episode") or "").isdigit()]
        aired_total = max(aired) if aired else 0
    except Exception:
        logger.exception("新作品入库读取 TMDB 集数失败: %s", t)
    out["aired_total"] = aired_total

    from task_service import _pansou_scan_lock as _lock
    if not _lock.acquire(blocking=False):
        out["message"] = "已有盘搜扫描在运行，稍后重试。"
        return out
    tried = 0
    notes: List[str] = []
    aborted = ""
    try:
        cfg = pansou_service.load_config()
        api_base = cfg.get("api_base") or pansou_service.DEFAULT_API_BASE
        # 用识别出的正式片名再搜一次（用户口语名可能是别名）
        kw = real_title if real_title and real_title != t else t
        try:
            raw = await asyncio.to_thread(pansou_service.search, kw, api_base=api_base,
                                          cfg=cfg, limit=pansou_service.MAX_LIMIT)
            if not raw and kw != t:
                raw = await asyncio.to_thread(pansou_service.search, t, api_base=api_base,
                                              cfg=cfg, limit=pansou_service.MAX_LIMIT)
        except Exception as e:
            logger.exception("新作品入库盘搜失败: %s", t)
            out["message"] = f"盘搜请求失败：{e}"
            return out
        items = _pick_fill_candidates(pansou_service.filter_results(raw, cfg), kw, eps)
        if not items:
            err = (pansou_service.get_status().get("error") or "").strip()
            out["message"] = f"盘搜没有「{kw}」的可用资源" + (f"（{err}）" if err else "")
            return out
        # 新作品入库策略（与补缺集不同）：
        #   ① 真整包优先（tier 0 的「1-191集」/「全集」，再 tier 1 的「更新至N集」），
        #      同级按声称集数从大到小 —— 实测「更新至 121 集」只有 38 个视频，
        #      「更201集」更是单文件；旧逻辑把它们当整包容错，入库停在 38 集。
        #   ② 其余按集号从小到大逐条铺（E01 → E02 …），不要只抢最新集。
        def _import_key(it: Dict[str, Any]):
            note = (it.get("note") or "").lower()
            tier = _pack_tier(note)
            top = _pack_top_episode(it.get("note") or "")
            return (tier, -top if tier <= 1 else top)
        ordered = sorted(items, key=_import_key)
        # 一条整包通常能吃下全部集数；但实测盘搜的「整包」常是吹水标题
        # （称 121 集实际 38 集），要留够名额继续试下一条更优整包，
        # 所以缺集多时把尝试上限抬到 20（每条内部还有 115 请求节流）。
        shots = len(ordered) if aired_total else max(1, int(max_shares or 6))
        shots = max(1, min(shots, 20))
        for it in ordered[:shots]:
            tried += 1
            try:
                r = await ts.process_pansou_share(it, cfg, dry_run=False,
                                                  ignore_done=True, no_transfer=True,
                                                  expect_tmdb_id=tmdb_id)
            except Exception as e:
                logger.exception("新作品入库处理分享失败 %s", it.get("share_code"))
                r = {"status": "失败", "detail": str(e), "added_count": 0}
            detail = str(r.get("detail") or "")
            if detail and ("限制本账号接收" in detail or "4200041" in detail):
                aborted = detail
                break
            added = int(r.get("added_count") or 0)
            if added > 0:
                notes.append(f"{r.get('status')} {added} 个"
                             f"（{(it.get('note') or '')[:40]}）")
                got = len(_eps_now())
                # 只有「已拿满 TMDB 已播出集数」才提前停；没有 TMDB 集数时
                # 退化为「至少 3 集且候选已用完」，绝不因为 3 集就断。
                if aired_total and got >= aired_total:
                    break
                if not aired_total and got >= 3 and tried >= shots:
                    break
            if ts_is_blocked(ts):
                break
            await asyncio.sleep(2)
    finally:
        _lock.release()

    after_eps = _eps_now()
    out.update(ok=True, after=max(after_eps) if after_eps else 0,
               imported=len(after_eps), episodes=sorted(after_eps), tried=tried)
    if aborted:
        out["message"] = aborted + f"；已入库 {len(after_eps)} 集后停止。"
    elif after_eps:
        shown = "、".join(str(x) for x in sorted(after_eps)[:15])
        more = "…" if len(after_eps) > 15 else ""
        out["message"] = f"「{real_title}」入库 {len(after_eps)} 集（{shown}{more}）。"
    elif notes:
        out["message"] = "没有入库新内容：" + "；".join(notes)
    else:
        out["message"] = f"检查了 {tried} 个候选分享，没有可入库的资源。"
    return out


# ---------------------------------------------------------------------------
# 检查引擎
# ---------------------------------------------------------------------------

_EP_RE = None


def _episode_in_note(note: str) -> int:
    """从盘搜标题里粗取最大集号（'更201集' / '更新至12集' / 'EP12' / '第12集'）。取不到返回 0。"""
    global _EP_RE
    if _EP_RE is None:
        import re
        _EP_RE = re.compile(
            # 更201集 / 更新至 12 集 / 更新到12集 / 至12集
            r"[更更新至到]+\s*(\d{1,4})\s*[集话話期]"
            r"|[Ee][Pp]?\s*(\d{1,4})"
            r"|第\s*(\d{1,4})\s*[集话話期]"
            r"|[Ss]\d{1,2}\s*[Ee]\s*(\d{1,4})"
            # 「1-191集」区间：取区间上界
            r"|(\d{1,4})\s*[-－~～]\s*(\d{1,4})\s*[集话話]")
    if not note:
        return 0
    best = 0
    for m in _EP_RE.finditer(note):
        # group(5)/(6) 是区间上下界，只认上界；其余四组都是单值
        for idx, g in enumerate(m.groups(), start=1):
            if idx == 5:
                continue
            if g and g.isdigit():
                v = int(g)
                if 0 < v < 10000 and v > best:
                    best = v
    return best


def _title_tokens(title: str) -> List[str]:
    """作品名的匹配词：全名 + 去掉季/年份后的主词（中文年番常带「第X季」）。"""
    import re
    t = (title or "").strip().lower()
    if not t:
        return []
    toks = [t]
    base = re.sub(r"第[一二三四五六七八九十\d]+季", "", t)
    base = re.sub(r"[（(].*?[)）]", "", base).strip()
    if base and base != t:
        toks.append(base)
    return [x for x in dict.fromkeys(toks) if x]


def _pick_candidates(items: List[Dict[str, Any]],
                     title: str,
                     current_episode: int = 0) -> List[Dict[str, Any]]:
    """盘搜结果过滤 + 排序：只留标题命中作品的，带集号的按集号降序在前。

    标题里写明「只到第 N 集」且 N <= 已入库集数的候选直接丢掉 —— 那些是
    我们早就追上的旧资源，每轮重挖只会白白新建 share_links 记录。
    """
    toks = _title_tokens(title)
    if not toks:
        return []
    hits: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, it in enumerate(items):
        note = (it.get("note") or "").lower()
        if not any(tok in note for tok in toks):
            continue
        ep = _episode_in_note(it.get("note") or "")
        if current_episode and ep and ep <= current_episode:
            continue
        hits.append((ep, -idx, it))
    hits.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [h[2] for h in hits]


async def check_follow(follow: Dict[str, Any],
                       force: bool = False) -> Dict[str, Any]:
    """检查一部追剧：到更新日就去盘搜找新集并转存。返回 {ok, found, message, ...}。"""
    ts = _task_service()
    out: Dict[str, Any] = {"ok": False, "found": False, "message": "",
                           "drama_id": follow.get("id"),
                           "title": follow.get("title"),
                           "current_episode": int(follow.get("current_episode") or 0),
                           "new_episode": 0}

    if (follow.get("status") or STATUS_ACTIVE) == STATUS_COMPLETED:
        out["message"] = "该剧已标记为完结，不再检查。"
        return out
    if (follow.get("status") or STATUS_ACTIVE) == STATUS_PAUSED and not force:
        out["message"] = "该剧已暂停追更。"
        return out

    client = ts._client_or_none()
    if not client:
        out["message"] = "115 未登录，无法检查。"
        return out
    # 接收熔断只影响「转存」；不转存模式（直出 STRM）不调 receive 接口，不受它约束
    if ts._own_share_transfer():
        from task_service import _receive_block_status
        blocked = _receive_block_status()
        if blocked:
            out["message"] = blocked
            return out

    # 与盘搜扫描互斥：拿不到锁说明已有扫描在跑，本轮跳过（别排队，60 秒后还会再来）
    from task_service import _pansou_scan_lock as _lock
    if not _lock.acquire(blocking=False):
        out["message"] = "已有盘搜扫描在运行，稍后重试。"
        return out
    try:
        cur = _sync_progress(follow)
        out["current_episode"] = cur

        # 是否到了该查的时候（后台循环用 next_check_at 过滤；手动「立即检查」force=True 跳过）
        if not force:
            at = _parse_ts(follow.get("next_check_at"))
            if at and at > _now() + timedelta(minutes=2):
                out["ok"] = True
                out["message"] = f"还没到检查时间（{at.strftime('%m-%d %H:%M')}）。"
                out["new_episode"] = cur
                return out

        cfg = pansou_service.load_config()
        api_base = cfg.get("api_base") or pansou_service.DEFAULT_API_BASE
        keyword = follow.get("title") or ""
        try:
            raw = await asyncio.to_thread(pansou_service.search, keyword,
                                          api_base=api_base, cfg=cfg,
                                          limit=pansou_service.MAX_LIMIT)
        except Exception as e:
            logger.exception("追剧盘搜失败 drama=%s", follow.get("id"))
            raw = []
            out["message"] = f"盘搜请求失败：{e}"

        items = _pick_candidates(pansou_service.filter_results(raw, cfg), keyword,
                                 current_episode=cur)
        if not items:
            err = (pansou_service.get_status().get("error") or "").strip()
            msg = out["message"] or (
                f"盘搜没有「{keyword}」的新资源" + (f"（{err}）" if err else ""))
            # 没搜到任何候选：属于「暂时没有资源」，按 6 小时节奏慢慢等，别 30 分钟打一轮
            next_check = _fmt_ts(_now() + timedelta(seconds=CHECK_WAIT_SECONDS))
            DramaModel.update(follow["id"], next_check_at=next_check,
                              last_check_at=_fmt_ts(_now()), last_result=msg)
            out.update(ok=True, message=msg, next_check_at=next_check,
                       new_episode=cur, current_episode=cur)
            return out

        # 逐条处理，最多 MAX_SHARES_PER_CHECK。
        # 判「有新集」看的是**进度是否前进**（入库后集号 > 处理前），
        # 不是「有没有入库」——盘搜常给出比当前进度更旧的集，那也是新增，
        # 但追剧语义里不算「更新了」。
        base_ep = cur
        tried = 0
        hit_share = ""
        for it in items[:max(1, MAX_SHARES_PER_CHECK * 2)]:
            if tried >= MAX_SHARES_PER_CHECK:
                break
            tried += 1
            try:
                r = await ts.process_pansou_share(it, cfg, dry_run=False,
                                                  ignore_done=True,
                                                  no_transfer=True)
            except Exception as e:
                logger.exception("追剧处理分享失败 %s", it.get("share_code"))
                r = {"status": "失败", "detail": str(e), "added_count": 0}
            if int(r.get("added_count") or 0) > 0:
                now_ep = _sync_progress(follow)
                if now_ep > base_ep:
                    hit_share = it.get("share_code") or ""
                    out["found"] = True
                    break
            if ts_is_blocked(ts):
                break
            await asyncio.sleep(2)
    finally:
        _lock.release()

    new_ep = _sync_progress(follow)
    out["new_episode"] = new_ep
    out["current_episode"] = new_ep

    total = follow.get("total_episodes")
    done = bool(total) and new_ep >= int(total)
    if out["found"]:
        msg = (f"找到并入库到第 {new_ep} 集"
               + (f"（分享 {hit_share}）" if hit_share else "") + "。")
        # 新集入库 → 推送通知（总开关关掉时 notify_update 内部直接返回）
        try:
            note = await notify_update(follow, base_ep, new_ep)
            out["notified"] = note.get("sent")
        except Exception:
            logger.exception("追剧通知异常 drama=%s", follow.get("id"))
    else:
        msg = (f"检查了 {tried} 个候选分享，没有比第 {new_ep} 集更新的可入库资源。")

    if done:
        DramaModel.update(follow["id"], status=STATUS_COMPLETED,
                          last_check_at=_fmt_ts(_now()), last_result=msg,
                          last_found_episode=new_ep, next_check_at=None)
        out["message"] = msg + " 已达到总集数，标记为完结。"
        out["ok"] = True
        return out

    # 有新集 → 按 TMDB 排下一个更新日；没新集 → 也重算一次（刚播那天 30 分钟后重试，
    # 老剧补档 / 播出已久则退到 6 小时后再看，避免每 30 分钟打一轮盘搜和 115）
    await async_refresh_air_dates(follow)
    next_check = follow.get("next_check_at") or ""
    DramaModel.update(follow["id"], last_check_at=_fmt_ts(_now()),
                      last_result=msg, last_found_episode=new_ep)
    out.update(ok=True, message=msg, next_check_at=next_check)
    return out


def notify_enabled() -> bool:
    """新集通知总开关（默认开）。"""
    return (SettingsModel.get(K_NOTIFY, "1") or "1") == "1"


def _notify_text(follow: dict, old_ep: int, new_ep: int) -> str:
    title = follow.get("title") or ""
    season = int(follow.get("season") or 1)
    if int(new_ep or 0) > 0:
        return (f"【追剧更新】《{title}》S{season:02d} 已入库第 {new_ep} 集"
                + (f"（上次第 {old_ep} 集）" if old_ep else "") + "。")
    return f"【追剧更新】《{title}》有新内容入库。"


async def notify_update(follow: dict, old_ep: int, new_ep: int) -> Dict[str, Any]:
    """新集入库通知：写 AI 会话（网页聊天页轮询可见）+ QQ 主人私聊。

    两步各自 try/except，失败只记日志，绝不影响追剧主流程。
    """
    if not notify_enabled():
        return {"sent": False, "reason": "disabled"}
    text = _notify_text(follow, old_ep, new_ep)
    res: Dict[str, Any] = {"sent": False, "chat": False, "qq": False, "text": text}
    try:
        AiChatMessageModel.create(NOTIFY_SESSION, "assistant", text)
        res["chat"] = True
    except Exception:
        logger.exception("追剧通知写入会话失败 drama=%s", follow.get("id"))
    try:
        import qq_service
        owner = SettingsModel.get("qq_user_openid", "") or ""
        if owner and qq_service.is_bound():
            await qq_service.send_c2c(owner, text)
            res["qq"] = True
    except Exception:
        logger.exception("追剧通知 QQ 推送失败 drama=%s", follow.get("id"))
    res["sent"] = bool(res["chat"] or res["qq"])
    return res


def ts_is_blocked(ts) -> bool:
    """115 接收被限（4200041）→ 立即停手，继续打只会加重风控。

    不转存模式下不调 receive 接口，熔断与它无关 → 恒为 False。
    """
    try:
        from task_service import _is_receive_blocked, task_service as _ts
        return bool(_ts._own_share_transfer() and _is_receive_blocked())
    except Exception:
        return False


async def run_due_checks() -> Dict[str, Any]:
    """后台循环入口：把到期的追剧逐个检查一遍。"""
    now_text = _fmt_ts(_now())
    due = DramaModel.list_due(now_text)
    if not due:
        return {"checked": 0, "found": 0}
    checked = found = 0
    for follow in due:
        try:
            r = await check_follow(follow)
            checked += 1
            if r.get("found"):
                found += 1
            if ts_is_blocked(None):
                logger.warning("追剧检查因 115 接收限制中止")
                break
        except Exception:
            logger.exception("追剧检查异常 drama=%s", follow.get("id"))
            try:
                DramaModel.update(follow["id"], last_check_at=_fmt_ts(_now()),
                                  last_result="检查异常，稍后重试")
            except Exception:
                pass
        await asyncio.sleep(3)
    return {"checked": checked, "found": found}
