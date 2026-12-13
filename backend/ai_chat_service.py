"""
AI 助手 —— 用自然语言管理整个程序。

安全模型（重要）：
    LLM **只负责**把自然语言映射成「意图 + 参数」，**执行权在后端白名单里**。
    任何 LLM 输出都要过两道关：
      ① 意图必须在 EXECUTORS / PLAN_BUILDERS 枚举里（枚举里根本没有的意图 → 拒绝）；
      ② 执行前再校验参数里没有禁止字段（如 delete_after=True、auto_cancel_shares）。
    所以「取消所有分享 / 改自动取消总闸 / 删链接记录 / 改违规监控开关」这类操作
    LLM 永远够不到 —— 不是靠 prompt 约束，是靠代码里根本没有那条路径。

两段式确认（破坏性操作）：
    PLAN_BUILDERS 里的意图不直接执行，先在 ai_chat_plans 表落一条 pending 计划，
    回复「计划：…；确认执行请回复『确认』」。用户回「确认」后才真正执行。
    同一会话只保留一个待确认计划（新建计划时旧的自动标 rejected）。

会话历史存 ai_chat_messages 表（一条 user + 一条 assistant），最多带 20 条进 LLM。
"""
import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from database import (ShareLinkModel, MediaModel, SettingsModel, TaskModel,
                      AiChatMessageModel, AiChatPlanModel)

logger = logging.getLogger(__name__)

# 延迟 import，避免模块级循环依赖（task_service → library_service → ai_service）
import ai_service
import category_rules


def _task_service():
    from task_service import task_service
    return task_service


# ---------------------------------------------------------------------------
# 意图枚举与说明（注入 LLM system prompt）
# ---------------------------------------------------------------------------

INTENT_DESCRIPTIONS: Dict[str, str] = {
    "media.stats": "查看媒体库与分享链接的统计数字（各分类数量、链接总数）",
    "media.list": "列出媒体库条目，可带分类(movie/tv/variety/anime/cartoon/doc)与关键词",
    "media.scan": "扫描分享链接记录，正则识别文件名并入库媒体库（只入库，不删数据）",
    "media.scrape_one": "对指定 media_id 的媒体条目做 TMDB 刮削（补中文名/海报/简介/评分）",
    "media.scrape_all": "批量 TMDB 刮削媒体库（limit 条，默认只刮没封面的）",
    "media.identify_one": "对指定 media_id 跑 AI 重识别 + TMDB 刮削，并重命名 STRM 文件",
    "link.list": "列出分享链接记录，可带 status(pending/saved/shared/completed/failed)与 limit",
    "link.rename": "对指定 link_ids 的分享记录做 AI 识别改名 + 同步媒体库",
    "link.process": "处理用户给的 115 分享链接文本（转存→整理→分享→生成STRM）",
    "pansou.scan": "按**已配置的监控关键词**跑一轮盘搜扫描并入库；关键词为空时按全量最新收录扫描（dry_run=true 只预演不转存）",
    "pansou.search": "按用户给的关键词**即时搜索**盘搜资源，只列出候选分享链接，不转存不入库",
    "pansou.monitor": "开启/关闭盘搜自动监控，或修改它的关键词/间隔/条数/入库年份范围等配置",
    "pansou.fill": "按媒体库里已有的分集作品去盘搜找缺失的集数，只生成指向原分享的 STRM 直链入库（不转存、不占网盘；只新增缺集，不动已有）",
    "pansou.import": "把媒体库里**还没有**的作品按名字去盘搜并入库（可一次多部；同样不转存，只生成 STRM 直链）",
    "library.organize": "扫描源目录视频→TMDB识别→按作品整理→生成永久分享",
    "cleanup.violations": "扫描违规分享并列出清单（只报告，不取消任何分享）",
    "strm.sync": "巡检本地 STRM 与 115 媒体库，缺失的自动补传",
    "strm.regenerate": "按当前模式重新生成指定 link_ids 的 STRM 文件",
    "play.source": "切换播放来源开关：auto(自动) / original(添加时的原链接) / mine(自己转存分享后的链接)",
    "drama.add": "把作品加入追剧日历，到官方更新日自动盘搜找资源并生成 STRM 直链入库（不转存）",
    "drama.list": "查看追剧清单（追到第几集、下次什么时候检查）",
    "drama.check": "立即检查某部追剧有没有新集（会真的盘搜并生成 STRM 直链入库，不转存）",
    "drama.remove": "从追剧日历移除某部作品（不影响已入库的媒体）",
    "drama.update": "修改追剧配置：每周几更新 / 更新时刻 / 总集数 / 暂停或恢复",
}

# 直接执行、回复结果（只读 + 低危）
EXECUTORS = (
    "media.stats", "media.list", "media.scan",
    "media.scrape_one", "media.scrape_all", "media.identify_one",
    "link.list", "cleanup.violations", "play.source",
    "strm.sync", "pansou.scan", "pansou.search",
    "drama.add", "drama.list",
)

# 先出计划、用户确认后才执行（破坏性）
PLAN_BUILDERS = (
    "link.rename", "link.process", "pansou.monitor", "pansou.fill",
    "pansou.import",
    "library.organize", "strm.regenerate",
    "drama.check", "drama.remove", "drama.update",
)

ALL_INTENTS = tuple(EXECUTORS) + tuple(PLAN_BUILDERS)

# 参数里绝对不允许出现的字段（防止 LLM 借某个意图夹带禁操作）
# 注："enabled" 不在其中 —— pansou.monitor 用它开关「盘搜自动监控」（可逆、低危）；
# 「违规分享监控」总闸仍由 monitor_enabled / cleanup_monitor_enabled 挡住，意图层也不提供
# 任何能触达违规监控开关的 intent。
FORBIDDEN_PARAMS = {
    "delete_after", "auto_cancel", "auto_cancel_shares", "cleanup_after_share",
    "cancel_share", "cancel_shares", "purge", "delete_link", "delete_links",
    "monitor_enabled", "cleanup_monitor_enabled",
}

# 用户回复「确认」的识别词
_CONFIRM_RE = re.compile(r"^(确认|确定|执行|可以|好的?|好|ok|okay|yes|y|确认执行|开始执行|同意)[\s!。.!]*$", re.I)
_CANCEL_RE = re.compile(r"^(取消|算了|不用|不|否|no|n|放弃)[\s!。.!]*$", re.I)

_HISTORY_LIMIT = 20

_SYSTEM_PROMPT = """你是「115 分享媒体库管理助手」，用中文回复用户。

你的唯一职责：把用户的自然语言请求映射成下面定义的一个 **意图 + 参数**，由后端程序真正执行。
你**不能**自己执行任何操作，也不要编造执行结果。

可用意图（intent 必须严格取下面这些值之一）：
{intent_list}

参数说明：
- media.list: category(可选，movie/tv/variety/anime/cartoon/doc), keyword(可选), limit(可选，默认20)
- media.scrape_one / media.identify_one: media_id(必填，整数)
- media.scrape_all: limit(可选，整数，默认50)
- link.list: status(可选)，limit(可选，默认20)
- link.rename: link_ids(必填，整数数组), apply_library(可选，默认true), scrape(可选，默认true)
- link.process: text(必填，用户给的115分享链接原文)
- pansou.scan: dry_run(可选，默认true)。**只适用于「按已配置的监控关键词跑一轮」，不需要用户给关键词**；关键词为空时就是全量最新收录扫描
- pansou.search: keyword(必填，用户要搜的作品名/资源名), limit(可选，默认10), cloud(可选，逗号分隔的网盘类型，如 "115,quark"；留空=搜全部可搜网盘：115/夸克/百度/天翼/UC)。
  ⚠️ 用户说「搜一下 XX」「找一下 XX 的资源」「有没有 XX」→ 一律用 pansou.search，把 XX 填进 keyword，**不要用 pansou.scan**
  ⚠️ 用户明确指定网盘（「搜夸克的 XX」「只看百度盘」「115 搜 XX」）→ cloud 填该网盘类型（115/quark/baidu/tianyi/uc）；没指定就留空，搜全部
  ⚠️ 目前只 115 支持自动入库播放；夸克/百度/天翼/UC 的搜索结果只展示，暂未接入入库（后续阶段开放）。回复里对非 115 结果标注网盘名即可
- pansou.monitor: enabled(可选，true=开启盘搜自动监控 / false=关闭), keywords(可选，字符串数组), interval(可选，整数秒), limit(可选，整数), min_year(可选，整数，作品年份下限，0=不限), max_year(可选，整数，作品年份上限，0=不限)
  ⚠️ 用户说「开启盘搜监控」「打开盘搜自动监控」「把盘搜监控关掉/暂停」→ 一律用 pansou.monitor，enabled 填 true/false
  ⚠️ 用户说「不要 2012 年前的视频入库」「2012 年以前的别入库」「只要近年/2020 年之后的」→ 一律用 pansou.monitor，把年份填进 min_year/max_year（「不要早于2012」= min_year 2012）。用户没提年份就别填这两个字段
  ⚠️ 关键词为空并不代表不能监控：空关键词 = 监控盘搜全量最新收录。用户问「没有关键词是不是全部监控」→ 回答「是的」并说明这是全量监控，不要说搜不到
- pansou.fill: title(可选，作品名；不给则扫描媒体库里全部「集数不完整」的分集作品), max_works(可选，本次最多补几部作品，默认 5，上限 20), episodes(可选，整数数组，只补这些集号)
  ⚠️ 用户说「补齐缺失集数」「补全没入库的集」「把断更的集补齐」「让媒体库的剧集补全」→ 一律用 pansou.fill
  ⚠️ 用户点名了具体集号（「补 192 和 193 集」「把第 12、13 集补上」「缺的 5 集补一下」）→ 填 episodes=[192,193]，并把作品名填进 title；**只补点名的集，不要顺带补其它缺集**
  ⚠️ 只给集号没给作品名（「补 192、193 集」）→ 若上下文能确定作品就填 title，否则 title 留空并让用户在回复里补充作品名（不要猜作品）
  ⚠️ 「开启盘搜监控，然后补齐缺失集数」这类一句话两件事 → 只填 pansou.monitor(enabled=true)，并在 reply 里说明补集需另发一句「补齐缺失集数」
  ⚠️ 这是「按媒体库现有作品补缺集」，与 pansou.scan（按盘搜关键词扫全部）和 pansou.search（只搜不存）都不是一回事
  ⚠️ 补集的入库方式是**不转存**：只生成指向原分享的 STRM 直链，不往用户 115 网盘写文件。
     回复里别用「转存」这个词；用户问「会占我网盘吗」→ 回答不会
- pansou.import: titles(必填，字符串数组，作品名列表), category(可选，movie/tv/anime/cartoon，默认按动漫处理)
  ⚠️ 用户说「入库 XX」「把 XX 加进来」「入库 XX 和 YY 两部动漫」「帮我下 XX」→ 一律用 pansou.import，把作品名逐个填进 titles
  ⚠️ 「入库」= 媒体库里有记录并能播放，**不是**转存。不要因此去用 link.process
  ⚠️ 与 pansou.fill 的区别：pansou.fill 只补媒体库里**已有**作品的缺集；作品库里一条都没有 → 必须用 pansou.import
  ⚠️ 用户一句话里带多部作品 → titles 填多个，不要只处理第一部
- library.organize: sources(必填，字符串数组，源目录cid或路径), library_cid(可选，整理目标目录cid)
- strm.regenerate: link_ids(可选，整数数组；不给则按 status 选)
- play.source: source(必填，只能是 auto / original / mine)
- drama.add: title(必填，作品名), season(可选，默认1), update_weekday(可选，1=周一…7=周日), total_episodes(可选), update_time(可选，如 "20:00")
  ⚠️ 用户说「追一下 XX」「追剧 XX」「追 XX」「帮我盯着 XX 更新」「订阅 XX」→ 一律用 drama.add，把作品名填进 title
- drama.list: 无参数
- drama.check: drama_id(可选，整数；不给则检查全部到期的)
- drama.remove: drama_id 或 title(必填其一)
- drama.update: drama_id 或 title(必填其一), update_weekday(1-7) / update_time("20:00") / total_episodes / status(paused|active)

安全边界（用户要求也无法执行，直接说明不支持）：
- 取消分享、取消全部分享：不能做。
- 开关「自动取消违规分享」总闸：不能做。
- 删除分享链接记录：不能做。
- 删除网盘源文件：不能做。
- 打开/关闭违规分享监控：不能做。
- 修改「违规监控」的扫描间隔：不能做。
注意：上面禁止的是「违规分享监控」；**「盘搜自动监控」的开关是允许的**，用 pansou.monitor + enabled。
如果用户要求这些，intent 填 "unknown"，并在 reply 里说明不支持及原因。

输出格式（只输出一个 JSON 对象，不要 markdown 代码块，不要多余解释）：
{{"intent": "<意图枚举或unknown>", "params": {{...}}, "reply": "<给用户看的一句话，说明你理解要做什么>", "destructive": true或false}}

判定规则：
- destructive=true 当且仅当该意图会修改数据（改名、转存、整理、分享、刮削写库、改配置、重生成STRM）。
- 只读查询（统计、列表、扫描清单、违规清单）destructive=false。
- 意图无法匹配时 intent="unknown"，params={{}}，reply 说明你能做什么。
"""


def _build_system_prompt() -> str:
    lines = []
    for name in ALL_INTENTS:
        lines.append(f"- {name}: {INTENT_DESCRIPTIONS.get(name, '')}")
    return _SYSTEM_PROMPT.format(intent_list="\n".join(lines))


# ---------------------------------------------------------------------------
# 计划（两段式确认）
# ---------------------------------------------------------------------------

def _make_plan(session_id: str, user_message: str, intent: str,
               params: Dict[str, Any], summary_lines: List[str],
               reply: str) -> Dict[str, Any]:
    """生成一条待确认计划（同会话只保留一个 pending）。"""
    AiChatPlanModel.reject_pending(session_id)
    # 摘要行统一去掉行首的「· 」：纯文本回复由 _plan_text 再补上，
    # 前端计划卡由 CSS 的 .plan-line::before 画圆点，避免出现两个符号
    clean_lines = [str(l).lstrip("·• ").strip() for l in (summary_lines or []) if str(l).strip()]
    plan = {
        "intent": intent,
        "params": params or {},
        "summary_lines": clean_lines,
    }
    plan_id = AiChatPlanModel.create(
        session_id=session_id, user_message=user_message, reply=reply,
        intent=intent, plan_json=json.dumps(plan, ensure_ascii=False))
    plan["id"] = plan_id
    return plan


def _plan_text(plan: Dict[str, Any], noop: bool = False) -> str:
    lines = plan.get("summary_lines") or []
    body = "\n".join(f"· {str(l).lstrip('· ').strip()}" for l in lines)
    if noop:
        return body
    return f"我准备执行以下操作：\n{body}\n确认无误请回复「确认」执行，回「取消」放弃。"


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------

async def _ex_media_stats(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    # 按「作品」口径（一部剧不论多少集算 1 部），同时给出集数，避免用户误解。
    counts = {c: MediaModel.count_works(category=c) for c in category_rules.ALL_CATEGORIES}
    total_media = MediaModel.count_works()
    total_episodes = MediaModel.count_episodes()
    link_counts = {
        "total": ShareLinkModel.count(),
        "completed": ShareLinkModel.count(status="completed"),
        "shared": ShareLinkModel.count(status="shared"),
        "failed": ShareLinkModel.count(status="failed"),
        "pending": ShareLinkModel.count(status="pending"),
    }
    cats = "、".join(f"{category_rules.category_label(c)} {counts[c]}" for c in category_rules.ALL_CATEGORIES)
    reply = f"媒体库共 {total_media} 部（{cats}），合计 {total_episodes} 集。" \
            f"分享链接共 {link_counts['total']} 条，" \
            f"已完成 {link_counts['completed']}、已分享 {link_counts['shared']}、失败 {link_counts['failed']}。"
    return reply, {"media_total": total_media, "media_counts": counts,
                   "media_episodes": total_episodes,
                   "link_counts": link_counts}


async def _ex_media_list(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    category = (params.get("category") or "").strip() or None
    keyword = (params.get("keyword") or "").strip() or None
    limit = int(params.get("limit") or 20)
    if category and not category_rules.is_valid_category(category):
        category = None
    items = MediaModel.list_all(category=category, keyword=keyword, limit=limit)
    if not items:
        return "媒体库里没有匹配的条目。", {"items": [], "count": 0}
    lines = []
    for it in items[:limit]:
        cat = category_rules.category_label(it.get("category"))
        year = it.get("year") or "—"
        lines.append(f"· {it.get('name')}（{year}，{cat}）")
    reply = f"媒体库匹配到 {len(items)} 条：\n" + "\n".join(lines)
    return reply, {"items": items, "count": len(items)}


async def _ex_media_scan(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """扫描分享链接记录入库（正则识别）。"""
    statuses = params.get("statuses") or ["completed", "shared"]
    processed = 0
    for st in statuses:
        for link in ShareLinkModel.list_all(status=st, limit=10000):
            fname = link.get("file_name")
            if not fname:
                continue
            info = ai_service.regex_parse(fname)
            strm_path = link.get("strm_path")
            name = (info.get("title") or "").strip() or fname.rsplit(".", 1)[0].strip() or fname
            MediaModel.upsert(
                name=name, category=info["category"], year=info.get("year"),
                season=info.get("season"), episode=info.get("episode"),
                source_link_id=link["id"], source_name=fname,
                strm_path=strm_path,
                strm_name=Path(strm_path).name if strm_path else None,
                file_size=link.get("file_size"),
                identify_source="regex",
            )
            processed += 1
    counts = {c: MediaModel.count_works(category=c) for c in category_rules.ALL_CATEGORIES}
    reply = (f"扫描完成，处理 {processed} 条分享记录，"
             f"媒体库现有 {MediaModel.count_works()} 部（{MediaModel.count_episodes()} 集）。")
    return reply, {"processed": processed, "counts": counts}


async def _ex_media_scrape_one(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import tmdb_service
    media_id = int(params.get("media_id") or 0)
    item = MediaModel.get(media_id)
    if not item:
        return f"媒体条目 {media_id} 不存在。", {"ok": False}
    t = await tmdb_service.scrape(item.get("name") or "", item.get("year"), item.get("category"))
    if not t:
        return f"「{item.get('name')}」TMDB 未命中（检查 Key/代理，或标题太特殊）。", {"ok": False}
    cat = category_rules.classify_by_genres(t.get("genres") or [],
                                            t.get("media_type") or "movie",
                                            t.get("name") or item.get("name") or "",
                                            t.get("keywords") or [])
    if not (t.get("genres") or []):
        cat = t.get("media_type") or item.get("category")
    MediaModel.update(media_id, name=t["name"], year=t.get("year"), category=cat,
                      poster_url=t.get("poster_url") or None, overview=t.get("overview") or None,
                      rating=t.get("rating"), tmdb_id=t.get("tmdb_id") or None,
                      original_name=t.get("original_name") or None,
                      identify_source="tmdb")
    return f"「{item.get('name')}」已刮削为「{t['name']}」，分类 {category_rules.category_label(cat)}。", \
        {"ok": True, "tmdb": t}


async def _ex_media_scrape_all(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import tmdb_service
    limit = int(params.get("limit") or 50)
    reclassify = bool(params.get("reclassify"))
    items = MediaModel.list_all(limit=2000)
    if reclassify:
        todo = [it for it in items
                if not it.get("poster_url") or it.get("category") in ("movie", "tv")][:limit]
    else:
        todo = [it for it in items if not it.get("poster_url")][:limit]
    ok = fail = 0
    scraped: Dict[str, Any] = {}
    for it in todo:
        tkey = "|".join([(it.get("name") or "").strip().lower(),
                         str(it.get("year") or ""), it.get("category") or ""])
        if tkey in scraped:
            t = scraped[tkey]
        else:
            t = await tmdb_service.scrape(it.get("name") or "", it.get("year"), it.get("category"))
            scraped[tkey] = t
        if not t:
            fail += 1
            continue
        cat = category_rules.classify_by_genres(t.get("genres") or [],
                                                t.get("media_type") or "movie",
                                                t.get("name") or it.get("name") or "",
                                                t.get("keywords") or [])
        if not (t.get("genres") or []):
            cat = t.get("media_type") or it.get("category")
        MediaModel.update(it["id"], name=t["name"], year=t.get("year"), category=cat,
                          poster_url=t.get("poster_url") or None, overview=t.get("overview") or None,
                          rating=t.get("rating"), tmdb_id=t.get("tmdb_id") or None,
                          original_name=t.get("original_name") or None,
                          identify_source="tmdb")
        ok += 1
    return f"批量刮削完成：成功 {ok}，失败 {fail}（共 {len(todo)} 条待刮）。", \
        {"ok": ok, "fail": fail, "total": len(todo)}


async def _ex_media_identify_one(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    media_id = int(params.get("media_id") or 0)
    item = MediaModel.get(media_id)
    if not item:
        return f"媒体条目 {media_id} 不存在。", {"ok": False}
    source = item.get("source_name") or item.get("name")
    info = (await ai_service.recognize_names([source]))[0]
    info = await ai_service.enrich_with_tmdb(info, scrape=bool(params.get("scrape", True)))
    old_path = item.get("strm_path")
    new_strm_path = None
    new_strm_name = item.get("strm_name")
    if old_path and Path(old_path).exists():
        new_strm = Path(old_path).parent / f"{_sanitize_filename(info['new_name'])}.strm"
        if new_strm != Path(old_path):
            Path(old_path).rename(new_strm)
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
        ShareLinkModel.update(item["source_link_id"], file_name=info["new_name"],
                              strm_path=new_strm_path)
    return f"「{item.get('name')}」已重新识别为「{info['new_name']}」，分类 {category_rules.category_label(info['category'])}。", \
        {"ok": True, "old": item.get("name"), "new": info["new_name"]}


async def _ex_link_list(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    status = (params.get("status") or "").strip() or None
    limit = int(params.get("limit") or 20)
    rows = ShareLinkModel.list_all(status=status, limit=limit)
    if not rows:
        return "没有匹配的分享链接记录。", {"items": [], "count": 0}
    lines = []
    for r in rows[:limit]:
        lines.append(f"· #{r['id']} {r.get('file_name') or '(无名)'} —— {r.get('status')}")
    return f"找到 {len(rows)} 条分享记录：\n" + "\n".join(lines), \
        {"items": rows, "count": len(rows)}


async def _ex_cleanup_violations(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """只扫描、只报告，绝不取消（取消是禁操作）。"""
    import cleanup_service
    ts = _task_service()
    client = ts._client_or_none()
    if not client:
        return "115 未登录，无法扫描违规分享。", {"ok": False}
    # 全量分享列表是同步翻页请求：进线程，避免堵死事件循环（QQ 长连接）
    r = await asyncio.to_thread(cleanup_service.scan_shares, client)
    violations = r.get("violations") or []
    if not violations:
        return (f"扫描完成：共 {r.get('total', 0)} 个分享，未发现违规"
                f"（含违规文件标记 {r.get('vio_file_count', 0)} 个）。"), r
    lines = [f"· {v.get('title') or v.get('share_code')}（share_state={v.get('share_state')}）"
             for v in violations[:20]]
    reply = (f"扫描完成：共 {r.get('total', 0)} 个分享，发现 {len(violations)} 个违规：\n"
             + "\n".join(lines)
             + "\n（仅报告，我没有取消任何分享——取消分享需要你自己在界面操作。）")
    return reply, r


async def _ex_play_source(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import play_service
    src = (params.get("source") or "").strip().lower()
    if src not in play_service.PLAY_SOURCES:
        return f"播放来源只能是 {' / '.join(play_service.PLAY_SOURCES)}。", {"ok": False}
    play_service.set_play_source(src)
    label = play_service.PLAY_SOURCE_LABELS.get(src, src)
    return f"播放来源已切换为「{label}」。", {"ok": True, "source": src}


async def _ex_strm_sync(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    ts = _task_service()
    r = await asyncio.to_thread(ts.sync_strm_to_115)
    errs = r.get("errors") or []
    reply = (f"STRM 巡检完成：检查 {r.get('checked', 0)}，补传 {r.get('uploaded', 0)}，"
             f"重命名 {r.get('renamed', 0)}，失败 {r.get('failed', 0)}。")
    if errs:
        reply += f" 提示：{'；'.join(str(e) for e in errs[:3])}"
    return reply, r


async def _ex_pansou_scan(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """默认预演（dry_run=true），零转存。"""
    ts = _task_service()
    dry_run = params.get("dry_run")
    dry_run = True if dry_run is None else bool(dry_run)
    r = await ts.run_pansou_scan(dry_run=dry_run)
    if not r.get("success"):
        err = r.get("error") or "未知原因"
        if "关键词" in err:
            err += "（这是「按监控关键词扫描」；只想搜某个作品，直接说「搜一下 XX」即可）"
        return f"盘搜扫描未执行：{err}", r
    total = r.get("total") or 0
    added = r.get("added") or 0
    mode = "预演（未转存）" if dry_run else "正式执行"
    scope = "（未配置关键词 → 全量最新收录）" if r.get("full_scan") else ""
    return f"盘搜扫描{mode}完成{scope}：候选 {total}，新增 {added}。", r


async def _ex_pansou_search(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """按用户关键词即时搜盘搜，只列出候选，不转存不入库。

    cloud 可选参数（P1 多网盘）：逗号分隔的网盘类型，如 "115,quark"；
    留空默认搜全部已支持的网盘（115/夸克/百度/天翼/UC）。非 115 结果暂只展示，
    入库要等对应网盘接入（P2 起）。
    """
    import pansou_service
    keyword = str(params.get("keyword") or "").strip()
    try:
        limit = max(1, min(30, int(params.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    if not keyword:
        return "没听出你要搜什么资源，请把作品名说清楚一点（例如「搜一下凡人修仙传」）。", {"ok": False}
    # 网盘类型：用户指定则用指定的，否则搜全部已支持类型
    cloud_arg = str(params.get("cloud") or "").strip()
    if cloud_arg:
        # 白名单过滤，只认盘搜支持且本服务能归一化的 type
        wanted = {c.strip() for c in cloud_arg.split(",") if c.strip()}
        types = ",".join(t for t in pansou_service.SEARCHABLE_CLOUD_TYPES if t in wanted) or "115"
    else:
        types = ",".join(pansou_service.SEARCHABLE_CLOUD_TYPES)
    cfg = pansou_service.load_config()
    api_base = cfg.get("api_base") or pansou_service.DEFAULT_API_BASE
    raw = await asyncio.to_thread(pansou_service.search, keyword,
                                  api_base=api_base, cfg=cfg, limit=limit * 3,
                                  cloud_types=types)
    err = (pansou_service.get_status().get("error") or "").strip()
    if not raw:
        if err:
            return f"搜索「{keyword}」失败：{err}", {"ok": False, "keyword": keyword, "error": err}
        return f"盘搜里没搜到「{keyword}」的资源。", {"ok": True, "keyword": keyword, "items": []}
    items = pansou_service.filter_results(raw, cfg)[:limit]
    if not items:
        return (f"搜到 {len(raw)} 条「{keyword}」资源，但都被盘搜配置里的年份/黑白名单/格式过滤掉了。",
                {"ok": True, "keyword": keyword, "items": [], "filtered": len(raw)})
    # 同一分享常有多个域名条目 → 按 (provider, share_code) 去重
    seen_codes, uniq = set(), []
    for it in items:
        code = (it.get("provider") or "115") + "|" + (it.get("share_code") or it.get("url"))
        if code in seen_codes:
            continue
        seen_codes.add(code)
        uniq.append(it)
    items = uniq
    lines = []
    for i, it in enumerate(items, 1):
        note = (it.get("note") or "(无标题)").strip()
        note = re.sub(r"\s+", " ", note)[:80]
        url = it.get("url") or ""
        pwd = it.get("receive_code") or ""
        prov = (it.get("provider") or "115").upper()
        lines.append(f"{i}. [{prov}] {note}\n   {url}" + (f"（提取码 {pwd}）" if pwd else ""))
    prov_counts: Dict[str, int] = {}
    for it in items:
        prov_counts[it.get("provider") or "115"] = prov_counts.get(it.get("provider") or "115", 0) + 1
    prov_summary = "、".join(f"{p.upper()} {n}条" for p, n in prov_counts.items())
    reply = (f"盘搜「{keyword}」找到 {len(items)} 条资源（{prov_summary}）：\n"
             + "\n".join(lines)
             + "\n\n115 的链接发我可以帮你转存整理入库；其他网盘暂只展示，入库功能接入中。")
    return reply, {"ok": True, "keyword": keyword, "items": items,
                   "count": len(items), "cloud": types}


# ---------------------------------------------------------------------------
# 追剧日历
# ---------------------------------------------------------------------------

def _drama_lookup(params: Dict[str, Any]):
    """按 drama_id / title 找一条追剧记录，返回 (record|None, 错误文案)。"""
    from database import DramaModel
    raw_id = params.get("drama_id")
    if raw_id not in (None, ""):
        try:
            did = int(raw_id)
        except (TypeError, ValueError):
            did = 0
        if did:
            row = DramaModel.get(did)
            if row:
                return row, ""
            return None, f"找不到追剧记录 #{did}。"
    title = str(params.get("title") or "").strip()
    if title:
        row = DramaModel.find_by_title(title)
        if row:
            return row, ""
        return None, f"追剧里没有「{title}」。"
    return None, "需要说明是哪部剧（剧名或 id）。"


async def _ex_drama_add(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import drama_service
    title = str(params.get("title") or "").strip()
    if not title:
        return "要追哪部剧？告诉我作品名就行，例如「追一下凡人修仙传」。", {"ok": False}
    from database import DramaModel
    exist = DramaModel.find_by_title(title)
    if exist:
        return (f"「{exist.get('title')}」已经在追剧清单里了（{exist.get('status')}，"
                f"已追到第 {exist.get('current_episode') or 0} 集）。"), {"ok": True, "item": exist}
    item = await drama_service.add_follow(
        title=title,
        season=params.get("season") or 1,
        tmdb_id=str(params.get("tmdb_id") or ""),
        update_weekday=params.get("update_weekday"),
        total_episodes=params.get("total_episodes"),
        update_time=str(params.get("update_time") or drama_service.DEFAULT_UPDATE_TIME),
    )
    lines = [f"已把「{item.get('title')}」加入追剧日历。",
             f"· 进度：{item.get('progress_text')}"]
    if item.get("next_air_text"):
        lines.append(f"· {item.get('next_air_text')}")
    lines.append(f"· 下次检查：{item.get('next_text')}")
    if not item.get("tmdb_id"):
        lines.append("· 提示：TMDB 没匹配到这部剧，播出日期只能靠你填的「每周几更新」；"
                     "可以在追剧卡里点「刷新日期」再试。")
    lines.append("到更新日我会自动去盘搜找最新集，为原分享生成 STRM 直链入库（不转存、不占网盘）。")
    return "\n".join(lines), {"ok": True, "item": item}


async def _ex_drama_list(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import drama_service
    items = drama_service.list_follows()
    if not items:
        return ("追剧清单是空的。说「追一下凡人修仙传」就能加一部。", {"items": [], "count": 0})
    lines = []
    for d in items:
        line = f"· {d.get('title')} —— {d.get('progress_text')}"
        if d.get("next_text"):
            line += f" · 下次检查 {d.get('next_text')}"
        if (d.get("status") or "active") != "active":
            line += f"（{d.get('status_label')}）"
        lines.append(line)
    return f"追剧清单（{len(items)} 部）：\n" + "\n".join(lines), \
        {"items": items, "count": len(items)}


def _plan_drama_check(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    import drama_service
    raw_id = params.get("drama_id")
    title = str(params.get("title") or "").strip()
    if raw_id not in (None, "") or title:
        row, err = _drama_lookup(params)
        if not row:
            return [f"· {err}"], {"drama_id": None}
        return ([f"· 立即检查「{row.get('title')}」有没有新集，找到就生成 STRM 直链入库（不转存）",
                 f"· 当前进度：{drama_service.decorate(row).get('progress_text')}"],
                {"drama_id": row["id"]})
    rows = drama_service.list_follows(status="active")
    lines = [f"· 立即检查全部 {len(rows)} 部追更中的作品，找到新集就生成 STRM 直链入库（不转存）"]
    for r in rows[:10]:
        lines.append(f"  - {r.get('title')}：{r.get('progress_text')}")
    return lines, {"drama_id": None}


async def _do_drama_check(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import drama_service
    from database import DramaModel
    did = params.get("drama_id")
    if did:
        row = DramaModel.get(int(did))
        rows = [row] if row else []
    else:
        rows = DramaModel.list_all(status="active")
    if not rows:
        return "没有可检查的追剧。", {"ok": True, "checked": 0}
    lines, found = [], 0
    for row in rows:
        try:
            r = await drama_service.check_follow(row, force=True)
        except Exception as e:
            lines.append(f"· {row.get('title')}：检查失败（{e}）")
            continue
        if r.get("found"):
            found += 1
        lines.append(f"· {row.get('title')}：{r.get('message')}")
    head = f"追剧检查完成：检查 {len(rows)} 部，找到新集 {found} 部。" if found \
        else f"追剧检查完成：检查 {len(rows)} 部，都没有可入库的新集。"
    return head + "\n" + "\n".join(lines), {"ok": True, "checked": len(rows), "found": found}


def _plan_drama_remove(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    row, err = _drama_lookup(params)
    if not row:
        return [f"· {err}"], {"drama_id": None}
    return ([f"· 从追剧日历移除「{row.get('title')}」",
             "· 只删追剧配置：已入库的媒体、115 分享、网盘文件都不动"],
            {"drama_id": row["id"], "title": row.get("title")})


async def _do_drama_remove(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    from database import DramaModel
    did = params.get("drama_id")
    if not did:
        return "没有指定要移除的追剧。", {"ok": False}
    row = DramaModel.get(int(did))
    if not row:
        return "这条追剧记录已经不存在了。", {"ok": False}
    DramaModel.delete(int(did))
    return (f"已把「{row.get('title')}」从追剧日历移除。"
            f"已入库的媒体和分享都还在。"), {"ok": True, "id": int(did)}


def _plan_drama_update(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    row, err = _drama_lookup(params)
    if not row:
        return [f"· {err}"], {"drama_id": None}
    from database import DramaModel
    real = dict(row)
    lines = [f"· 修改「{row.get('title')}」的追剧设置："]
    if params.get("update_weekday") not in (None, ""):
        try:
            wd = int(params["update_weekday"])
        except (TypeError, ValueError):
            wd = 0
        if 1 <= wd <= 7:
            real["update_weekday"] = wd
            lines.append(f"  - 每周更新日 → 周{'一二三四五六日'[wd - 1]}")
    if params.get("update_time"):
        real["update_time"] = str(params["update_time"]).strip()
        lines.append(f"  - 更新时刻 → {real['update_time']}")
    if params.get("total_episodes") not in (None, ""):
        try:
            total = int(params["total_episodes"])
        except (TypeError, ValueError):
            total = 0
        if total > 0:
            real["total_episodes"] = total
            lines.append(f"  - 总集数 → {total}")
    if params.get("status"):
        st = str(params["status"]).strip().lower()
        if st in ("paused", "active"):
            real["status"] = st
            lines.append(f"  - 状态 → {'暂停追更' if st == 'paused' else '恢复追更'}")
    if len(lines) == 1:
        lines.append("  - （没有识别出要改的项）")
    return lines, {"drama_id": row["id"], "patch": {
        k: real.get(k) for k in ("update_weekday", "update_time", "total_episodes", "status")
        if k in real}}

async def _do_drama_update(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import drama_service
    from database import DramaModel
    did = params.get("drama_id")
    patch = params.get("patch") or {}
    if not did:
        return "没有指定要修改的追剧。", {"ok": False}
    row = DramaModel.get(int(did))
    if not row:
        return "这条追剧记录已经不存在了。", {"ok": False}
    DramaModel.update(int(did), **patch)
    row = DramaModel.get(int(did)) or row
    await drama_service.async_refresh_air_dates(row)
    row = DramaModel.get(int(did)) or row
    item = drama_service.decorate(row)
    return (f"「{item.get('title')}」的追剧设置已更新：{item.get('progress_text')}，"
            f"下次检查 {item.get('next_text')}。"), {"ok": True, "item": item}


def _plan_link_rename(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    ids = [int(i) for i in (params.get("link_ids") or []) if str(i).strip().isdigit()]
    lines = []
    for lid in ids:
        link = ShareLinkModel.get(lid)
        if not link:
            lines.append(f"· #{lid}（记录不存在，将跳过）")
            continue
        lines.append(f"· #{lid} {link.get('file_name') or '(无名)'} → AI 识别后改为规范命名")
    if not lines:
        lines.append("· 没有指定要改名的链接")
    return lines, {"link_ids": ids}


def _plan_link_process(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    from p115_client import extract_115_links_from_text
    text = str(params.get("text") or "")
    links = extract_115_links_from_text(text)
    lines = [f"· 处理分享链接 {l[1]}" + (f"（提取码 {l[2]}）" if l[2] else "") for l in links]
    if not lines:
        lines.append("· 没有解析到 115 分享链接")
    return lines, {"text": text, "link_count": len(links)}


def _plan_pansou_monitor(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    import pansou_service
    cur = pansou_service.load_config()
    patch: Dict[str, Any] = {}
    lines = []
    if params.get("enabled") is not None:
        val = params["enabled"]
        if isinstance(val, str):
            on = val.strip().lower() in ("1", "true", "yes", "on", "开", "开启", "打开", "启用")
        else:
            on = bool(val)
        patch["enabled"] = on
        lines.append(f"· 盘搜自动监控 → {'开启' if on else '关闭'}")
    if params.get("keywords"):
        kws = [str(k).strip() for k in params["keywords"] if str(k).strip()]
        patch["keywords"] = kws
        lines.append(f"· 关键词改为：{'、'.join(kws) or '(空)'}")
    if params.get("interval") is not None:
        patch["interval"] = int(params["interval"])
        lines.append(f"· 扫描间隔改为 {patch['interval']} 秒")
    if params.get("limit") is not None:
        patch["limit"] = int(params["limit"])
        lines.append(f"· 每关键词取 {patch['limit']} 条")
    for key, label in (("min_year", "入库年份下限"), ("max_year", "入库年份上限")):
        if params.get(key) is None:
            continue
        try:
            y = max(0, min(2100, int(params[key])))
        except (TypeError, ValueError):
            continue
        patch[key] = y
        if y:
            op = "早于" if key == "min_year" else "晚于"
            lines.append(f"· {label} {y}（{op} {y} 年的作品不入库）")
        else:
            lines.append(f"· {label}取消（0=不限）")
    if not lines:
        lines.append("· 没有需要修改的监控配置")
    lines.append(f"· 当前状态：{'已开启' if cur.get('enabled') else '已关闭'}")
    lines.append(f"· 当前关键词：{'、'.join(cur.get('keywords') or []) or '(空，= 全量最新收录)'}")
    my, xy = int(cur.get("min_year") or 0), int(cur.get("max_year") or 0)
    if my or xy:
        lines.append(f"· 当前年份范围：{my or '不限'} — {xy or '不限'}")
    return lines, patch


def _plan_library_organize(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    sources = [str(s).strip() for s in (params.get("sources") or []) if str(s).strip()]
    library_cid = str(params.get("library_cid") or "").strip()
    lines = [f"· 扫描源目录：{s}" for s in sources] or ["· 未指定源目录（将用已保存的源目录配置）"]
    lines.append(f"· 整理目标目录：{library_cid or '(用已保存的整理目录配置)'}")
    lines.append("· 只整理+分享，不删除网盘源文件")
    return lines, {"sources": sources, "library_cid": library_cid}


def _plan_strm_regenerate(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    ids = [int(i) for i in (params.get("link_ids") or []) if str(i).strip().isdigit()]
    if not ids:
        status = (params.get("status") or "completed").strip()
        ids = [r["id"] for r in ShareLinkModel.list_all(status=status, limit=200)]
    lines = []
    for lid in ids[:50]:
        link = ShareLinkModel.get(lid)
        if link:
            lines.append(f"· #{lid} {link.get('file_name') or '(无名)'} → 重新生成 STRM")
    if not lines:
        lines.append("· 没有匹配的链接")
    return lines, {"link_ids": ids}


def _sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', " ", name).strip()


# ---------------------------------------------------------------------------
# 盘搜补缺集
# ---------------------------------------------------------------------------

def _plan_pansou_fill(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    import drama_service
    title = str(params.get("title") or "").strip()
    try:
        max_works = max(1, min(20, int(params.get("max_works") or 5)))
    except (TypeError, ValueError):
        max_works = 5
    # 用户点名的集号（「补 192 和 193 集」）：只补这些，别的缺集不动
    req: List[int] = []
    raw_eps = params.get("episodes")
    if isinstance(raw_eps, (int, str)):
        raw_eps = [raw_eps]
    for x in (raw_eps or []):
        s = str(x).strip()
        if s.isdigit() and int(s) not in req:
            req.append(int(s))
    req.sort()

    # 只给了集号没给作品名时，要把全库都过一遍再按「谁真缺这些集」定位，
    # 不能被 max_works 截断（缺集最多的前 5 部里不一定有目标作品）
    works = drama_service.list_incomplete_works(
        max_works=999 if (req and not title) else max_works, title=title or None)
    if not works:
        lines = [f"· 媒体库里没有标题命中「{title}」的分集作品"] if title \
            else ["· 媒体库里的分集作品集号都连续，没有明显缺集（可点名某部剧再补）"]
        return lines, {"title": title, "works": [], "max_works": max_works}
    # 点名集号时只留「这些集确实缺」的作品；不传集的保持原样
    if req:
        narrowed = []
        for w in works:
            in_req = [x for x in req if x in w["missing"]]
            if in_req:
                narrowed.append((w, in_req))
        if not narrowed:
            lines = [f"· 「{title or '媒体库'}」里第 "
                     + "、".join(str(x) for x in req)
                     + " 集都已入库，无需补集"]
            return lines, {"title": title, "works": [], "max_works": max_works,
                           "noop": True}
        works = [w for w, _ in narrowed]
    lines = [f"· 盘搜补缺集：本次处理 {len(works)} 部作品（只新增库里没有的集，不动已有记录）",
             "· 入库方式：不转存。只为原分享生成 STRM 直链，不往你的 115 网盘写任何文件"]
    for w in works[:20]:
        target = [x for x in req if x in w["missing"]] if req else w["missing"]
        shown = "、".join(str(x) for x in target[:10]) + \
                ("…" if len(target) > 10 else "")
        extra = ""
        if req:
            others = [x for x in w["missing"] if x not in req]
            if others:
                extra = f"；其余缺集（{len(others)} 集）本次不补"
        lines.append(f"  - {w['title']}：已有 {len(w['episodes'])} 集，"
                     f"最高第 {w['top']} 集，本次补 {len(target)} 集（{shown}）{extra}")
    lines.append("· 先试「全集/合集」类整包分享（能一次拆出多集），再逐条补缺集分享；"
                 "每个间隔 2 秒，避免 115 风控")
    return lines, {"title": title, "max_works": max_works, "episodes": req,
                   "works": [{"title": w["title"], "tmdb_id": w["tmdb_id"],
                              # 每部作品各自的点名集号（取交集，避免把不存在的集传下去）
                              "episodes": [x for x in req if x in w["missing"]] if req else []}
                             for w in works]}


async def _do_pansou_fill(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import drama_service
    ts = _task_service()
    if not ts._client_or_none():
        return "115 未登录，未执行。", {"ok": False}
    works = params.get("works") or []
    title = str(params.get("title") or "").strip()
    if not works and title:
        works = [{"title": title, "tmdb_id": ""}]
    if not works:
        return "没有要补集的作品。", {"ok": False, "works": []}
    lines, results, total_added, blocked = [], [], 0, ""
    for w in works[:20]:
        eps = [int(x) for x in (w.get("episodes") or [])
               if str(x).strip().isdigit()]
        try:
            r = await drama_service.fill_work(
                title=w.get("title") or "", tmdb_id=str(w.get("tmdb_id") or ""),
                force=True, episodes=eps or None)
        except Exception as e:
            logger.exception("补集失败: %s", w.get("title"))
            lines.append(f"· {w.get('title')}：补集失败（{e}）")
            continue
        total_added += int(r.get("added") or 0)
        results.append(r)
        lines.append(f"· {w.get('title')}：{r.get('message')}")
        if r.get("message") and ("4200041" in r["message"] or "限制接收" in r["message"]
                                 or "限制本账号接收" in r["message"]):
            blocked = r["message"]
            break
    head = (f"补缺集完成：处理 {len(results)} 部，新增入库 {total_added} 集。"
            if total_added else f"补缺集完成：处理 {len(results)} 部，都没有可补的新集。")
    if blocked:
        head += " 已因 115 接收限制提前停止。"
    return head + "\n" + "\n".join(lines), \
        {"ok": True, "works": results, "added": total_added}


# ---------------------------------------------------------------------------
# 新作品入库（按名字盘搜 → 直链入库）
# ---------------------------------------------------------------------------

def _plan_pansou_import(params: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    import drama_service
    raw = params.get("titles")
    if isinstance(raw, str):
        raw = [raw]
    titles: List[str] = []
    for x in (raw or []):
        s = str(x or "").strip()
        if s and s not in titles:
            titles.append(s)
    category = str(params.get("category") or "").strip()
    if not titles:
        return ["· 没有指明要入库哪部作品"], {"titles": [], "category": category}
    # 已在库的直接告诉用户，别让他白等
    in_lib, new_ones = [], []
    for t in titles[:10]:
        try:
            rows = drama_service.MediaModel.list_by_work(name=t)
        except Exception:
            rows = []
        eps = {int(r.get("episode") or 0) for r in rows if r.get("episode")}
        if eps:
            in_lib.append((t, len(eps)))
        else:
            new_ones.append(t)
    lines = [f"· 盘搜入库：本次处理 {len(new_ones)} 部新作品"
             + (f"（另有 {len(in_lib)} 部已在媒体库，跳过）" if in_lib else ""),
             "· 入库方式：不转存。只为原分享生成 STRM 直链，不往你的 115 网盘写任何文件",
             "· 每部先用 TMDB 确认身份（认不出就不入库，防同名资源串号），再试最多 6 个候选分享"]
    if new_ones:
        lines.append("· 待入库：" + "、".join(new_ones[:10]))
    for t, n in in_lib:
        lines.append(f"  - {t}：媒体库已有 {n} 集，跳过（要补缺集请说「补齐缺失集数」）")
    return lines, {"titles": new_ones, "category": category,
                   "skipped": [t for t, _ in in_lib],
                   # 全在库里 → 无动作，别弹空计划卡
                   "noop": not new_ones}


async def _do_pansou_import(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import drama_service
    ts = _task_service()
    if not ts._client_or_none():
        return "115 未登录，未执行。", {"ok": False}
    titles = [str(x).strip() for x in (params.get("titles") or []) if str(x).strip()]
    category = str(params.get("category") or "").strip()
    if not titles:
        return "没有要入库的作品。", {"ok": False, "works": []}
    lines, results, total = [], [], 0
    blocked = ""
    for t in titles[:10]:
        try:
            r = await drama_service.import_work(t, category=category)
        except Exception as e:
            logger.exception("新作品入库失败: %s", t)
            lines.append(f"· {t}：失败（{e}）")
            continue
        total += int(r.get("imported") or 0)
        results.append(r)
        lines.append(f"· {t}：{r.get('message')}")
        if r.get("message") and ("4200041" in r["message"] or "限制本账号接收" in r["message"]):
            blocked = r["message"]
            break
    ok_cnt = sum(1 for r in results if int(r.get("imported") or 0) > 0)
    head = (f"入库完成：{len(results)} 部作品中，{ok_cnt} 部成功入库 {total} 集。"
            if total else f"入库完成：处理 {len(results)} 部，都没有可入库的资源。")
    if blocked:
        head += " 已因 115 接收限制提前停止。"
    return head + "\n" + "\n".join(lines), \
        {"ok": True, "works": results, "imported": total}


# ---------------------------------------------------------------------------
# 破坏性意图的真实执行（确认之后才走这里）
# ---------------------------------------------------------------------------

async def _do_link_rename(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    ids = [int(i) for i in (params.get("link_ids") or []) if str(i).strip().isdigit()]
    res = await rename_links(ids, apply_library=bool(params.get("apply_library", True)),
                             scrape=bool(params.get("scrape", True)))
    ok = sum(1 for r in res if r.get("success"))
    lines = []
    for r in res[:20]:
        if r.get("success"):
            lines.append(f"· #{r['link_id']} {r.get('old')} → {r.get('new')}")
        else:
            lines.append(f"· #{r.get('link_id')} 失败：{r.get('message')}")
    reply = f"改名完成：成功 {ok} / {len(res)}。" + ("\n" + "\n".join(lines) if lines else "")
    return reply, {"results": res, "ok": ok, "total": len(res)}


async def _do_link_process(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    from p115_client import extract_115_links_from_text
    text = str(params.get("text") or "")
    links = extract_115_links_from_text(text)
    if not links:
        return "没有解析到 115 分享链接，未执行。", {"ok": False}
    ts = _task_service()
    client = ts._client_or_none()
    if not client:
        return "115 未登录，未执行。", {"ok": False}
    link_dicts = [{"original_link": l[0], "share_code": l[1], "receive_code": l[2]} for l in links]
    target_cid = (SettingsModel.get("target_cid") or "").strip() or None
    library_cid = ((SettingsModel.get("library_cid") or "").strip()
                   or (SettingsModel.get("lib_library_cid") or "").strip())
    share_as_folder = (SettingsModel.get("share_as_folder", "1") or "1") == "1"
    task_id = TaskModel.create("process_links", total=len(link_dicts))
    asyncio.create_task(ts.process_share_links(
        task_id, link_dicts, target_cid=target_cid, library_cid=library_cid or None,
        share_as_folder=share_as_folder))
    return f"已开始处理 {len(link_dicts)} 个链接，任务号 {task_id}（转存→整理→分享→生成STRM）。", \
        {"ok": True, "task_id": task_id, "link_count": len(link_dicts)}


async def _do_pansou_monitor(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import pansou_service
    patch = {k: v for k, v in (params or {}).items()
             if k in ("enabled", "keywords", "interval", "limit",
                      "min_year", "max_year") and v is not None}
    if not patch:
        return "没有需要修改的监控配置。", {"ok": False}
    pansou_service.save_config(patch)
    st = pansou_service.get_status()
    on = "开启" if st.get("enabled") else "关闭"
    kws = '、'.join(st.get('keywords') or []) or '(空)'
    msg = f"盘搜监控配置已更新：{'、'.join(patch.keys())}。当前状态：{on}；关键词 {kws}。"
    my, xy = int(st.get("min_year") or 0), int(st.get("max_year") or 0)
    if my or xy:
        msg += f"\n年份范围：{my or '不限'} — {xy or '不限'} 年。"
    if patch.get("enabled") is True and not st.get("keywords"):
        msg += "\n关键词为空 → 按盘搜全量最新收录扫描（也能监控到东西，配几个关键词会更精准）。"
    return msg, {"ok": True, "status": st}


async def _do_library_organize(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    import library_service
    ts = _task_service()
    client = ts._client_or_none()
    if not client:
        return "115 未登录，未执行。", {"ok": False}
    sources = [str(s).strip() for s in (params.get("sources") or []) if str(s).strip()]
    if not sources:
        sources = [s.strip() for s in (SettingsModel.get("lib_sources") or "").splitlines() if s.strip()]
    if not sources:
        return "没有指定源目录，也未保存过源目录配置，未执行。", {"ok": False}
    library_cid = str(params.get("library_cid") or "").strip() or \
        (SettingsModel.get("lib_library_cid") or "").strip()
    if not library_cid:
        return "没有整理目标目录（library_cid），未执行。", {"ok": False}
    try:
        source_cids = [library_service.resolve_cid(client, s) for s in sources]
        lib_cid = library_service.resolve_cid(client, library_cid)
    except ValueError as e:
        return f"目录解析失败：{e}", {"ok": False}
    task_id = TaskModel.create("library_organize")
    asyncio.create_task(library_service.organize_and_share(
        task_id, client, source_cids, lib_cid, dry_run=False, delete_after=False))
    return f"媒体库整理已启动（任务号 {task_id}）：源目录 {len(source_cids)} 个，整理到 cid {lib_cid}，不删除源文件。", \
        {"ok": True, "task_id": task_id, "source_cids": source_cids, "library_cid": lib_cid}


async def _do_strm_regenerate(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    ts = _task_service()
    ids = [int(i) for i in (params.get("link_ids") or []) if str(i).strip().isdigit()]
    mode = (SettingsModel.get("strm_mode") or "").strip() or "redirect"
    ok = fail = 0
    for lid in ids:
        link = ShareLinkModel.get(lid)
        if not link:
            fail += 1
            continue
        try:
            pickcode = link.get("saved_pickcode") or ""
            fname = link.get("file_name") or f"video_{lid}"
            if mode == "redirect":
                await asyncio.to_thread(ts._generate_strm, lid, "", fname)
            elif pickcode:
                await asyncio.to_thread(ts._generate_strm, lid, pickcode, fname)
            else:
                raise RuntimeError("无 pickcode，无法生成直链模式 STRM")
            ok += 1
        except Exception as e:
            logger.warning("重生成 STRM 失败 link=%s: %s", lid, e)
            fail += 1
    return f"STRM 重生成完成：成功 {ok}，失败 {fail}。", {"ok": ok, "fail": fail, "total": len(ids)}


# 派发表：意图 → 执行器
_EXECUTOR_MAP = {
    "media.stats": _ex_media_stats,
    "media.list": _ex_media_list,
    "media.scan": _ex_media_scan,
    "media.scrape_one": _ex_media_scrape_one,
    "media.scrape_all": _ex_media_scrape_all,
    "media.identify_one": _ex_media_identify_one,
    "link.list": _ex_link_list,
    "cleanup.violations": _ex_cleanup_violations,
    "play.source": _ex_play_source,
    "strm.sync": _ex_strm_sync,
    "pansou.scan": _ex_pansou_scan,
    "pansou.search": _ex_pansou_search,
    "drama.add": _ex_drama_add,
    "drama.list": _ex_drama_list,
}

# 计划构建表：意图 → (构建清单函数, 真正执行函数)
_PLAN_MAP = {
    "link.rename": (_plan_link_rename, _do_link_rename),
    "link.process": (_plan_link_process, _do_link_process),
    "pansou.monitor": (_plan_pansou_monitor, _do_pansou_monitor),
    "pansou.fill": (_plan_pansou_fill, _do_pansou_fill),
    "pansou.import": (_plan_pansou_import, _do_pansou_import),
    "library.organize": (_plan_library_organize, _do_library_organize),
    "strm.regenerate": (_plan_strm_regenerate, _do_strm_regenerate),
    "drama.check": (_plan_drama_check, _do_drama_check),
    "drama.remove": (_plan_drama_remove, _do_drama_remove),
    "drama.update": (_plan_drama_update, _do_drama_update),
}


# ---------------------------------------------------------------------------
# AI 改名（从 main.py 下沉，返回结构保持不变）
# ---------------------------------------------------------------------------

async def rename_links(link_ids: List[int], apply_library: bool = True,
                       scrape: bool = True) -> List[Dict[str, Any]]:
    """对分享链接记录执行 AI 改名：重命名 STRM 文件 + 更新链接记录 + 同步媒体库。

    防超负荷：AI 识别一次批量提交（原本逐条调 = N 次请求），
    TMDB 刮削靠 tmdb_service 的缓存 + 节流控制频率。
    """
    results: List[Dict[str, Any]] = []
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
        # 识别结果条数必须与待处理条数一致，否则后面的链接会被 zip 静默跳过
        if len(infos) != len(links):
            infos = list(infos) + [{} for _ in range(len(links) - len(infos))]
    for (lid, link, fname), info in zip(links, infos):
        try:
            if not info:
                info = ai_service.regex_parse(fname)
            info = await ai_service.enrich_with_tmdb(info, scrape=scrape)
            new_name = info["new_name"]
            # 重命名 STRM 文件
            old_path = link.get("strm_path")
            new_strm_path = None
            if old_path and Path(old_path).exists():
                new_strm = Path(old_path).parent / f"{_sanitize_filename(new_name)}.strm"
                if new_strm != Path(old_path):
                    Path(old_path).rename(new_strm)
                new_strm_path = str(new_strm)
            ShareLinkModel.update(lid, file_name=new_name, strm_path=new_strm_path)
            # 同步媒体库（含 TMDB 刮削信息）
            if apply_library:
                tmdb = info.get("tmdb") or {}
                MediaModel.upsert(
                    name=info["title"], category=info["category"], year=info.get("year"),
                    season=info.get("season"), episode=info.get("episode"),
                    source_link_id=lid, source_name=fname,
                    strm_path=new_strm_path, strm_name=Path(new_strm_path).name if new_strm_path else None,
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
    return results


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def _sanitize_params(params: Any) -> Dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    out = {}
    for k, v in params.items():
        kl = str(k).strip().lower()
        if kl in FORBIDDEN_PARAMS:
            logger.warning("AI 助手请求含禁止参数，已丢弃: %s", k)
            continue
        out[kl] = v
    return out


def _history_messages(session_id: str) -> List[Dict[str, str]]:
    rows = AiChatMessageModel.list_by_session(session_id, limit=_HISTORY_LIMIT)
    return [{"role": r["role"], "content": r["content"]} for r in rows if r.get("content")]


async def _ask_llm(session_id: str, text: str,
                   model: Optional[str] = None) -> Tuple[Optional[str], Dict[str, Any], str]:
    """问 LLM 拿意图。返回 (intent, params, reply)；解析失败时 intent 为空串。

    :param model: AI 助手独立选的模型；为空则用「AI 中心」默认模型。
    """
    messages = _history_messages(session_id)
    messages.append({"role": "user", "content": text})
    content = await ai_service.call_llm_retry(messages, system=_build_system_prompt(),
                                               temperature=0.1, model=model)
    data = ai_service._extract_json(content)
    if not isinstance(data, dict):
        return "", {}, "我没听懂这个指令。可以换种说法，或直接问我「媒体库有多少条」这类查询。"
    intent = str(data.get("intent") or "").strip().lower()
    params = _sanitize_params(data.get("params"))
    reply = str(data.get("reply") or "").strip()
    return intent, params, reply


async def handle_message(session_id: str, text: str,
                         model: Optional[str] = None) -> Dict[str, Any]:
    """处理一条用户消息。

    :param model: 仅本次对话使用的模型（AI 助手可独立切模型）；为空用默认模型。
    返回 {"reply": str, "plan": dict|None, "intent": str,
          "needs_confirm": bool, "executed": bool}
    """
    session_id = (session_id or "web:default").strip() or "web:default"
    text = (text or "").strip()
    if not text:
        return {"reply": "消息是空的。", "plan": None, "intent": "",
                "needs_confirm": False, "executed": False}

    # ① 先看是不是在回应待确认计划
    pending = AiChatPlanModel.get_pending(session_id)
    if pending and (_CONFIRM_RE.match(text) or _CANCEL_RE.match(text)):
        ok = bool(_CONFIRM_RE.match(text))
        return await confirm_plan(pending["id"], ok)

    # ② 走 LLM 解析意图
    try:
        intent, params, reply = await _ask_llm(session_id, text, model=model)
    except Exception as e:
        logger.exception("AI 助手调用 LLM 失败")
        msg = f"AI 接口调用失败：{e}"
        AiChatMessageModel.create(session_id, "user", text)
        AiChatMessageModel.create(session_id, "assistant", msg)
        return {"reply": msg, "plan": None, "intent": "", "needs_confirm": False, "executed": False}

    if intent not in ALL_INTENTS:
        logger.info("AI 助手未识别意图: intent=%r params=%r reply=%r text=%r",
                    intent, params, reply[:80], text[:80])
        msg = reply or "我没听懂这个指令。"
        if intent == "unknown" and not reply:
            msg = "我没听懂这个指令。" + _capability_line()
        AiChatMessageModel.create(session_id, "user", text)
        AiChatMessageModel.create(session_id, "assistant", msg)
        return {"reply": msg, "plan": None, "intent": intent or "unknown",
                "needs_confirm": False, "executed": False}

    # ③ 只读/低危 → 直接执行
    if intent in EXECUTORS:
        fn = _EXECUTOR_MAP[intent]
        try:
            out_reply, data = await fn(params)
        except Exception as e:
            logger.exception("AI 助手执行 %s 失败", intent)
            out_reply = f"执行「{intent}」失败：{e}"
            data = {"ok": False}
        AiChatMessageModel.create(session_id, "user", text, intent=intent)
        AiChatMessageModel.create(session_id, "assistant", out_reply, intent=intent)
        return {"reply": out_reply, "plan": None, "intent": intent,
                "needs_confirm": False, "executed": True, "data": data}

    # ④ 破坏性 → 出计划，等确认
    builder, _ = _PLAN_MAP[intent]
    try:
        lines, real_params = builder(params)
    except Exception as e:
        logger.exception("AI 助手生成计划失败 %s", intent)
        msg = f"生成执行计划失败：{e}"
        AiChatMessageModel.create(session_id, "user", text, intent=intent)
        AiChatMessageModel.create(session_id, "assistant", msg, intent=intent)
        return {"reply": msg, "plan": None, "intent": intent,
                "needs_confirm": False, "executed": False}
    noop = bool(real_params.get("noop"))
    plan_text = _plan_text({"summary_lines": lines}, noop=noop)
    # 计划构建器判定「无需执行」（例如入库的作品全在库里）：直接回说明，不弹确认卡，
    # 否则用户确认一张什么都不做的空计划，会觉得助手在敷衍。
    if noop:
        AiChatMessageModel.create(session_id, "user", text, intent=intent)
        AiChatMessageModel.create(session_id, "assistant", plan_text, intent=intent)
        return {"reply": plan_text, "plan": None, "intent": intent,
                "needs_confirm": False, "executed": False}
    plan = _make_plan(session_id, text, intent, real_params, lines, plan_text)
    AiChatMessageModel.create(session_id, "user", text, intent=intent, plan_id=plan["id"])
    AiChatMessageModel.create(session_id, "assistant", plan_text, intent=intent, plan_id=plan["id"])
    return {"reply": plan_text, "plan": plan, "intent": intent,
            "needs_confirm": True, "executed": False}


async def confirm_plan(plan_id: int, ok: bool) -> Dict[str, Any]:
    """确认或拒绝一条待执行计划。"""
    row = AiChatPlanModel.get(plan_id)
    if not row:
        return {"reply": "找不到这条计划（可能已过期）。", "plan": None, "intent": "",
                "needs_confirm": False, "executed": False}
    session_id = row.get("session_id") or ""
    intent = row.get("intent") or ""
    try:
        plan_data = json.loads(row.get("plan_json") or "{}")
    except Exception:
        plan_data = {}
    plan = {"id": plan_id, "intent": intent,
            "params": plan_data.get("params") or {},
            "summary_lines": plan_data.get("summary_lines") or []}

    if not ok:
        AiChatPlanModel.update_status(plan_id, "rejected")
        msg = "已取消，没有执行任何操作。"
        AiChatMessageModel.create(session_id, "user", "确认", intent=intent, plan_id=plan_id)
        AiChatMessageModel.create(session_id, "assistant", msg, intent=intent, plan_id=plan_id)
        return {"reply": msg, "plan": plan, "intent": intent,
                "needs_confirm": False, "executed": False}

    # 执行前二次校验：意图必须在 PLAN_BUILDERS 里，参数不能含禁止字段
    if intent not in PLAN_BUILDERS or intent not in _PLAN_MAP:
        AiChatPlanModel.update_status(plan_id, "rejected")
        msg = "这条计划不允许执行，已拒绝。"
        AiChatMessageModel.create(session_id, "assistant", msg, intent=intent, plan_id=plan_id)
        return {"reply": msg, "plan": plan, "intent": intent,
                "needs_confirm": False, "executed": False}
    params = _sanitize_params(plan.get("params"))
    if any(k in FORBIDDEN_PARAMS for k in params):
        AiChatPlanModel.update_status(plan_id, "rejected")
        msg = "计划里含有不允许的操作，已拒绝。"
        AiChatMessageModel.create(session_id, "assistant", msg, intent=intent, plan_id=plan_id)
        return {"reply": msg, "plan": plan, "intent": intent,
                "needs_confirm": False, "executed": False}

    _, executor = _PLAN_MAP[intent]
    try:
        reply, data = await executor(params)
        status = "done"
    except Exception as e:
        logger.exception("AI 助手执行计划失败 %s", intent)
        reply = f"执行失败：{e}"
        data = {"ok": False}
        status = "failed"
    AiChatPlanModel.update_status(plan_id, status, reply=reply)
    AiChatMessageModel.create(session_id, "user", "确认", intent=intent, plan_id=plan_id)
    AiChatMessageModel.create(session_id, "assistant", reply, intent=intent, plan_id=plan_id)
    return {"reply": reply, "plan": plan, "intent": intent,
            "needs_confirm": False, "executed": True, "data": data}


def _capability_line() -> str:
    return "我可以做这些：" + "、".join(ALL_INTENTS) + "。"


def get_history(session_id: str, limit: int = 100) -> Dict[str, Any]:
    """取会话历史（消息 + 计划状态）。"""
    msgs = AiChatMessageModel.list_by_session(session_id, limit=limit)
    plans = AiChatPlanModel.list_by_session(session_id, limit=50)
    return {
        "session_id": session_id,
        "messages": msgs,
        "plans": plans,
        "pending_plan": AiChatPlanModel.get_pending(session_id),
    }


def clear_history(session_id: str) -> Dict[str, Any]:
    AiChatMessageModel.clear_session(session_id)
    AiChatPlanModel.clear_session(session_id)
    return {"message": "会话已清空"}
