"""模块 B：媒体库整理分享。

流程：指定多个 115 源目录 → 递归扫描视频文件 → regex+TMDB 识别 →
按作品分组 → 在视频根目录建作品文件夹并整理(重命名+移动) →
对作品根文件夹生成永久分享 → 分享成功后删除作品文件夹。

识别失败的文件：跳过不动（不分享不删）。
画质标签(4K/DV/HDR 等)：从原文件名提取并保留到标准名末尾。
"""
import asyncio
import json
import logging
import os
import re
import time
from collections import defaultdict
from typing import Dict, Any, List, Optional, Tuple

from p115_client import P115Client
from database import TaskModel, SettingsModel
from ai_service import regex_parse, VIDEO_EXT
import tmdb_service

logger = logging.getLogger(__name__)

SHARE_INTERVAL = float(os.getenv("LIBRARY_SHARE_INTERVAL", "3"))  # 防风控：分享间隔秒
MOVE_INTERVAL = float(os.getenv("LIBRARY_MOVE_INTERVAL", "0.5"))

# 画质标签提取（保留到标准名）
_QUALITY_TAGS = [
    ("4K", re.compile(r"(?:2160p|4K|UHD)", re.I)),
    ("DV", re.compile(r"\bDV\b|DoVi|Dolby ?Vision", re.I)),
    ("HDR", re.compile(r"HDR(?:10\+?)?", re.I)),
    ("1080p", re.compile(r"1080p", re.I)),
    ("720p", re.compile(r"720p", re.I)),
    ("BluRay", re.compile(r"BluRay|BDRip|REMUX", re.I)),
    ("WEB-DL", re.compile(r"WEB-?DL|WEBRip", re.I)),
]


def _extract_quality(name: str) -> str:
    tags = [label for label, pat in _QUALITY_TAGS if pat.search(name)]
    return " ".join(tags)


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', " ", s).strip(" .")


def _is_video(name: str) -> bool:
    return ("." + name.rsplit(".", 1)[-1].lower() if "." in name else "") in VIDEO_EXT


def _is_dir(item: Dict[str, Any]) -> bool:
    # 目录条目有 cid 且无 fid/s；文件条目有 fid
    return "cid" in item and "fid" not in item


def _item_id(item: Dict[str, Any]) -> str:
    return str(item.get("cid") or item.get("fid") or item.get("id"))


def scan_videos(client: P115Client, root_cid: str, root_path: str = "",
                errors: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """递归扫描某目录下所有视频文件，返回 [{name, fid, size, path, sha}]。

    :param errors: 可选收集器，扫描失败的目录路径会追加进来（用于区分「空目录」与「API 异常」）。
    """
    found: List[Dict[str, Any]] = []
    stack = [(root_cid, root_path or root_cid)]
    visited = set()
    while stack:
        cid, path = stack.pop()
        if cid in visited:
            continue
        visited.add(cid)
        try:
            items = client.list_all_files(cid=cid)
        except Exception as e:
            logger.warning(f"扫描目录 {path} 失败: {e}")
            if errors is not None:
                errors.append(f"{path}: {e}")
            continue
        for it in items:
            name = it.get("n") or it.get("name") or ""
            if not name:
                continue
            cur_path = f"{path}/{name}" if path else name
            if _is_dir(it):
                stack.append((_item_id(it), cur_path))
            elif _is_video(name):
                found.append({
                    "name": name,
                    "fid": str(it.get("fid")),
                    "size": it.get("s", 0),
                    "path": cur_path,
                    "sha": (it.get("sha") or "").upper(),
                })
    return found


async def identify_file(client: P115Client, name: str) -> Optional[Dict[str, Any]]:
    """识别单个视频：regex 解析标题/季集/年份 + TMDB 中文刮削。"""
    base = regex_parse(name)
    quality = _extract_quality(name)
    # TMDB 取中文名/年份
    tmdb = None
    if tmdb_service.tmdb_enabled():
        tmdb = await tmdb_service.scrape(base["title"], base.get("year"), base.get("category"))
    if tmdb:
        title = tmdb.get("name") or base["title"]
        year = tmdb.get("year") or base.get("year")
        category = "tv" if tmdb.get("media_type") == "tv" else base["category"]
        season = base.get("season")
        episode = base.get("episode")
    else:
        title = base["title"]
        year = base.get("year")
        category = base["category"]
        season = base.get("season")
        episode = base.get("episode")
    if not title:
        return None
    return {
        "title": _safe_name(title),
        "year": year,
        "category": category,
        "season": season,
        "episode": episode,
        "quality": quality,
        "tmdb_id": (tmdb or {}).get("tmdb_id"),
    }


def _group_key(info: Dict[str, Any]) -> str:
    """作品分组键：电影按 title+year；剧集按 title+year（同剧多集合并）。"""
    return f"{info['category']}|{info['title']}|{info.get('year') or ''}"


def _work_folder_name(info: Dict[str, Any]) -> str:
    year = info.get("year") or "Unknown"
    return _safe_name(f"{info['title']} ({year})")


def _episode_file_name(info: Dict[str, Any], ext: str) -> str:
    # Emby 通用标准：集文件名不带年份（年份已在作品目录名 Title (Year) 里）。
    # 格式: {title} S{NN}E{MM}【画质】.ext
    se = f"S{int(info.get('season') or 1):02d}E{int(info.get('episode') or 1):02d}"
    qual = f"【{info['quality']}】" if info.get("quality") else ""
    return _safe_name(f"{info['title']} {se}{qual}.{ext}")


def _movie_file_name(info: Dict[str, Any], ext: str) -> str:
    year = info.get("year") or "Unknown"
    qual = f"【{info['quality']}】" if info.get("quality") else ""
    return _safe_name(f"{info['title']} ({year}){qual}.{ext}")


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else "mp4"


async def organize_and_share(
    task_id: int,
    client: Optional[P115Client],
    source_cids: List[str],
    library_cid: str,
    dry_run: bool = True,
):
    """模块 B 主流程。

    :param source_cids: 待扫描的源目录 cid 列表
    :param library_cid: 视频根目录 cid（整理后的作品文件夹放这里）
    :param dry_run: True=只扫描+识别+打印整理/分享清单，不实际执行
    """
    if not client:
        TaskModel.update(task_id, status="failed", message="未登录 115 账号")
        return

    TaskModel.update(task_id, status="running", progress=0, message="扫描源目录视频文件...")
    all_videos: List[Dict[str, Any]] = []
    scan_errors: List[str] = []
    for cid in source_cids:
        all_videos.extend(scan_videos(client, cid, errors=scan_errors))
    if not all_videos and scan_errors:
        TaskModel.update(task_id, status="failed",
                         message=f"扫描失败：源目录全部读取异常（可能 115 接口临时受限，稍后重试）。错误: {scan_errors[:3]}")
        return
    TaskModel.update(task_id, total=len(all_videos), progress=0,
                     message=f"扫描到 {len(all_videos)} 个视频文件，开始识别...")

    # 识别（串行调用 TMDB，避免突发请求）
    identified: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for idx, v in enumerate(all_videos):
        info = await identify_file(client, v["name"])
        if not info or not info.get("title"):
            skipped.append(v)
        else:
            identified.append({**v, "info": info})
        TaskModel.update(task_id, progress=idx + 1,
                         message=f"识别中 {idx + 1}/{len(all_videos)}: {v['name'][:40]}")
        await asyncio.sleep(0.2)

    # 按作品分组
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in identified:
        groups[_group_key(item["info"])].append(item)

    # 生成预演/执行计划
    plan = []
    for gkey, members in groups.items():
        info = members[0]["info"]
        folder = _work_folder_name(info)
        files_plan = []
        for m in members:
            m_info = m["info"]  # 集号/画质逐集不同，用各文件自己的 info
            ext = _ext(m["name"])
            new_name = (_episode_file_name(m_info, ext) if m_info["category"] == "tv"
                        else _movie_file_name(m_info, ext))
            files_plan.append({"from": m["path"], "fid": m["fid"], "to": new_name})
        plan.append({
            "work": folder,
            "category": info["category"],
            "year": info.get("year"),
            "tmdb_id": info.get("tmdb_id"),
            "quality": info.get("quality"),
            "files": files_plan,
        })

    summary_msg = (f"扫描 {len(all_videos)} 视频，识别成功 {len(identified)}，"
                   f"识别失败跳过 {len(skipped)}，归并为 {len(plan)} 个作品")
    TaskModel.update(task_id, message=summary_msg + ("（预演，未执行）" if dry_run else ""))

    if dry_run:
        TaskModel.update(task_id, status="completed", progress=len(all_videos),
                         message=summary_msg + "；预演完成，未实际整理/分享/删除",
                         result=json.dumps({"dry_run": True, "plan": plan,
                                            "skipped": [s["path"] for s in skipped]},
                                           ensure_ascii=False))
        return

    # 正式执行
    share_ok, share_fail = 0, 0
    details = []
    for pi, p in enumerate(plan):
        work_folder = p["work"]
        TaskModel.update(task_id, message=f"整理作品 {pi+1}/{len(plan)}: {work_folder}")
        try:
            # 1. 在视频根目录建作品文件夹
            mkdir_r = client.create_directory(work_folder, parent_cid=library_cid)
            work_cid = (mkdir_r or {}).get("cid") or (mkdir_r or {}).get("file_id")
            if not work_cid and isinstance((mkdir_r or {}).get("data"), dict):
                work_cid = mkdir_r["data"].get("cid")
            if not work_cid:
                # 可能已存在：列出根目录找同名
                for it in client.list_all_files(library_cid):
                    if (it.get("n") or it.get("name")) == work_folder and _is_dir(it):
                        work_cid = _item_id(it); break
            if not work_cid:
                share_fail += 1
                details.append({"work": work_folder, "error": "建目录失败", "resp": mkdir_r})
                continue
            await asyncio.sleep(MOVE_INTERVAL)

            # 2. 逐个 move + rename 到作品文件夹
            for fp in p["files"]:
                client.move_file(work_cid, [fp["fid"]])
                await asyncio.sleep(MOVE_INTERVAL)
                client.rename_file(fp["fid"], fp["to"])
                await asyncio.sleep(MOVE_INTERVAL)

            # 3. 对作品文件夹生成永久分享
            TaskModel.update(task_id, message=f"生成分享: {work_folder}")
            sh = client.create_share([str(work_cid)], share_duration=-1)
            if not sh.get("state"):
                share_fail += 1
                details.append({"work": work_folder, "error": "创建分享失败", "resp": sh})
                continue
            sc = (sh.get("data") or {}).get("share_code")
            # 设长期 + 随机访问码 + 自动填充
            import random, string
            pwd = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
            client.update_share(sc, receive_code=pwd, share_duration=-1, auto_fill_recvcode=1)
            share_link = f"https://115.com/s/{sc}?password={pwd}"
            share_ok += 1
            details.append({"work": work_folder, "share_link": share_link,
                            "share_code": sc, "files": len(p["files"])})

            # 4. 分享成功后删除作品文件夹（用户授权：直接删不恢复）
            client.delete_files([str(work_cid)])
            await asyncio.sleep(SHARE_INTERVAL)
        except Exception as e:
            logger.exception(f"整理作品失败 {work_folder}: {e}")
            share_fail += 1
            details.append({"work": work_folder, "error": str(e)})

    TaskModel.update(task_id, status="completed", progress=len(all_videos),
                     message=f"完成：分享成功 {share_ok}，失败 {share_fail}，识别失败跳过 {len(skipped)}",
                     result=json.dumps({"share_ok": share_ok, "share_fail": share_fail,
                                        "skipped": [s["path"] for s in skipped],
                                        "details": details}, ensure_ascii=False))


def resolve_cid(client: P115Client, cid_or_path: str) -> str:
    """把用户输入的目录（cid 或绝对路径）解析成 cid。纯数字视为 cid，否则走 getid。"""
    if cid_or_path.isdigit():
        return cid_or_path
    r = client.get_cid_by_path(cid_or_path)
    data = r.get("data") if isinstance(r.get("data"), dict) else {}
    cid = data.get("cid") or (r.get("data") if isinstance(r.get("data"), str) else None)
    if not cid:
        raise ValueError(f"无法解析目录: {cid_or_path}（{r.get('error') or r}）")
    return str(cid)
