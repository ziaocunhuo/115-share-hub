"""
115网盘API客户端封装
支持扫码登录、Cookie登录、转存、分享、审核检查等功能
"""
import re
import time
import json
import base64
import hashlib
import logging
from typing import Optional, Dict, Any, List, Tuple
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import httpx
import qrcode
from io import BytesIO

from config import COOKIE_FILE, USER_AGENT

logger = logging.getLogger(__name__)

# 115 CDN 直链的 ?d= 签名段格式：d=vip-<uid>--1-0（中间是空的）。
# m115 通道（ufile/download）实测会把 pickcode 填进这个空位，
# 变成 d=vip-<uid>-<pickcode>-1-0，CDN 校验不过 → 403 "invalid signature"。
# 这种直链看着正常、点开就 403，只能从 URL 形态上识别出来。
_CDN_SIG_RE = re.compile(r"[?&]d=vip-[^&]*")


def _cdn_url_signature_ok(url: str) -> bool:
    """检查 CDN 直链的 d= 签名段是否被 pickcode 污染。

    正常形态：d=vip-1656216--1-0
    坏形态：  d=vip-1656216-d0i3eemo95jkpxyl9-1-0（中间多了一段 pickcode）
    """
    m = _CDN_SIG_RE.search(url or "")
    if not m:
        return True  # 没有 d= 段，交给实际请求去判断
    seg = m.group(0).split("=", 1)[1]
    parts = seg.split("-")
    # vip-<uid>--1-0 → 5 段且第 3 段为空
    return len(parts) == 5 and parts[2] == ""


class P115Client:
    """115网盘客户端"""
    
    BASE_URL = "https://webapi.115.com"
    PRO_API_URL = "https://proapi.115.com"
    
    def __init__(self, cookies: Optional[str] = None):
        self.cookies = cookies or ""
        self.client = httpx.Client(
            headers={
                "User-Agent": USER_AGENT,
                "Cookie": self.cookies,
                # 115 部分接口（如 share/snap）缺少 Referer 会返回 405
                "Referer": "https://115.com/",
            },
            timeout=30.0
        )
    
    def save_cookies(self):
        """保存cookies到文件"""
        COOKIE_FILE.write_text(self.cookies)
    
    @classmethod
    def load_cookies(cls) -> Optional[str]:
        """从文件加载cookies"""
        if COOKIE_FILE.exists():
            return COOKIE_FILE.read_text()
        return None
    
    def get_qrcode_token(self) -> Dict[str, Any]:
        """获取登录二维码token"""
        url = "https://qrcodeapi.115.com/api/1.0/web/1.0/token/"
        resp = self.client.get(url)
        return resp.json()
    
    def get_qrcode_image(self, token: str) -> bytes:
        """获取二维码图片"""
        url = f"https://qrcodeapi.115.com/api/1.0/web/1.0/qrcode?uid={token}"
        resp = self.client.get(url)
        return resp.content
    
    def check_qrcode_status(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """检查二维码状态（长轮询接口，约30秒超时返回）

        :param payload: get_qrcode_token 返回的完整 data，包含 uid/time/sign
        返回示例：
            等待扫码: {"state": 1, "code": 0, "data": {}}
            已扫码:   {"state": 1, "status": 1, ...}
            已确认:   {"state": 1, "status": 2, ...}
        """
        url = "https://qrcodeapi.115.com/get/status/"
        try:
            resp = self.client.get(url, params=payload, timeout=40.0)
            return resp.json()
        except httpx.TimeoutException:
            # 长轮询超时视为仍在等待
            return {"state": 1, "status": 0}

    def login_by_qrcode(self, uid: str) -> Dict[str, Any]:
        """通过二维码登录（需先在手机上扫码确认）

        :param uid: 二维码 token（get_qrcode_token 返回的 data.uid）
        """
        url = "https://qrcodeapi.115.com/app/1.0/alipaymini/1.0/login/qrcode/"
        resp = self.client.post(url, data={"account": uid}, timeout=40.0)

        # 防御：参数错误时 115 可能返回 HTML 错误页（HTTP 200）
        text = resp.text
        if not text or text.lstrip()[:1] == "<":
            return {"state": False, "message": "登录接口返回异常（HTML错误页）"}

        try:
            result = resp.json()
        except ValueError:
            return {"state": False, "message": "登录接口返回非JSON内容"}

        if result.get("state"):
            # 提取cookies
            cookie_data = result.get("data", {}).get("cookie", {})
            # 校验关键凭据：UID/CID/SEID 三者缺一不可，避免存入半套废会话
            missing = [k for k in ("UID", "CID", "SEID") if not cookie_data.get(k)]
            if missing:
                return {"state": False, "message": f"返回的Cookie缺少关键字段: {','.join(missing)}"}
            cookies = []
            for key, value in cookie_data.items():
                cookies.append(f"{key}={value}")
            self.cookies = "; ".join(cookies)
            self.client.headers["Cookie"] = self.cookies
            self.save_cookies()

        return result
    
    def login_by_cookie(self, cookies: str):
        """通过Cookie登录"""
        self.cookies = cookies
        self.client.headers["Cookie"] = cookies
        self.save_cookies()
    
    def check_login(self) -> bool:
        """检查登录状态"""
        try:
            url = f"{self.BASE_URL}/user/setting"
            resp = self.client.get(url)
            data = resp.json()
            return data.get("state", False)
        except Exception:
            return False
    
    def get_user_info(self) -> Dict[str, Any]:
        """获取用户信息"""
        url = f"{self.BASE_URL}/user/setting"
        resp = self.client.get(url)
        return resp.json()
    
    def parse_share_link(self, link: str) -> Tuple[Optional[str], Optional[str]]:
        """解析分享链接，返回(share_code, receive_code)"""
        # 匹配各种格式的115分享链接
        patterns = [
            r'https?://115\.com/s/([a-zA-Z0-9]+)(?:\?password=([a-zA-Z0-9]+))?',
            r'https?://115\.com/lb/([a-zA-Z0-9]+)',
            r'share_code=([a-zA-Z0-9]+).*?receive_code=([a-zA-Z0-9]+)',
        ]
        
        for pattern in patterns:
            match = re.search(pattern, link)
            if match:
                if len(match.groups()) == 2:
                    return match.group(1), match.group(2)
                elif len(match.groups()) == 1:
                    return match.group(1), None
        
        return None, None
    
    def get_share_info(self, share_code: str, receive_code: Optional[str] = None,
                       cid: str = "0", offset: int = 0) -> Dict[str, Any]:
        """获取分享链接信息。

        2026-09-25 实测：webapi.115.com/share/snap 被 WAF 风控拦截（405 + HTML 验证页，
        GET/POST 均如此，downurl 不受影响），改用 app 端
        proapi.115.com/android/2.0/share/snap —— 结构兼容（data.list/shareinfo），
        但字段名不同（fn/fs/sha1），此处归一化为旧结构（n/s/sha）供上层统一使用。

        :param cid: 分享内目录 id，用于递归探查目录分享的子内容（顶层默认 "0"）。
        :param offset: 分页偏移。2026-12-02 实测：单个目录超过 115 条时
                       count 是总数而 list 只回 115 条 —— 191 集的整包分享
                       只探到前 115 集就是这个原因，必须翻页。
        """
        params = {
            "share_code": share_code,
            "receive_code": receive_code or "",
            "cid": cid or "0",
            "offset": str(int(offset or 0)),
            "limit": "115",
        }
        # ① app 端点（当前可用）
        try:
            resp = self.client.get(f"{self.PRO_API_URL}/android/2.0/share/snap", params=params)
            d = resp.json()
            if d.get("state"):
                for f in (d.get("data") or {}).get("list") or []:
                    if isinstance(f, dict):
                        f.setdefault("n", f.get("fn"))
                        f.setdefault("s", f.get("fs"))
                        if f.get("sha1") and not f.get("sha"):
                            f["sha"] = f["sha1"]
                return d
            if d.get("error"):
                # 分享失效等业务错误：结构完整，回传给上层拿 error 文案
                return d
        except (httpx.HTTPError, ValueError) as e:
            logger.warning(f"android share/snap 请求失败，回退 webapi 端点: {e}")
        # ② 回退旧 webapi 端点（可能被风控 405 返回 HTML）
        resp = self.client.get(f"{self.BASE_URL}/share/snap", params=params)
        try:
            return resp.json()
        except ValueError:
            raise RuntimeError("115 分享信息接口被风控拦截，请稍后重试或重新登录 115")
    
    def save_share_files(
        self, 
        share_code: str, 
        receive_code: str, 
        file_ids: List[str],
        target_cid: str = "0"
    ) -> Dict[str, Any]:
        """转存分享文件"""
        url = f"{self.BASE_URL}/share/receive"
        data = {
            "share_code": share_code,
            "receive_code": receive_code,
            "file_id": ",".join(file_ids),
            "cid": target_cid,
            "userfile_repeat": "1"  # 自动重命名
        }
        resp = self.client.post(url, data=data)
        return resp.json()
    
    def get_file_info(self, file_id: str) -> Dict[str, Any]:
        """获取文件信息"""
        url = f"{self.BASE_URL}/files/file"
        params = {"file_id": file_id}
        resp = self.client.get(url, params=params)
        return resp.json()
    
    def create_share(self, file_ids: List[str], share_duration: int = -1) -> Dict[str, Any]:
        """创建分享链接（share_duration=-1 为长期有效）"""
        url = f"{self.BASE_URL}/share/send"
        data = {
            "file_ids": ",".join(file_ids),
            "ignore_warn": "1",
            "is_asc": "1",
            "order": "file_name",
            "share_duration": share_duration
        }
        resp = self.client.post(url, data=data)
        return resp.json()

    def update_share(
        self,
        share_code: str,
        receive_code: Optional[str] = None,
        share_duration: Optional[int] = None,
        auto_fill_recvcode: Optional[int] = None,
        action: Optional[str] = None
    ) -> Dict[str, Any]:
        """变更分享配置（长期有效、访问密码、自动填充口令、取消分享）

        :param share_code: 分享码
        :param receive_code: 访问密码（提取码）
        :param share_duration: 分享天数，-1 表示长期有效
        :param auto_fill_recvcode: 1 表示分享链接自动填充口令
        :param action: "cancel" 取消分享，"delete" 删除分享
        """
        url = f"{self.BASE_URL}/share/updateshare"
        data = {"share_code": share_code}
        if receive_code is not None:
            data["receive_code"] = receive_code
        if share_duration is not None:
            data["share_duration"] = share_duration
        if auto_fill_recvcode is not None:
            data["auto_fill_recvcode"] = auto_fill_recvcode
        if action is not None:
            data["action"] = action
        resp = self.client.post(url, data=data)
        return resp.json()

    def cancel_share(self, share_code: str) -> Dict[str, Any]:
        """取消分享"""
        return self.update_share(share_code, action="cancel")
    
    def check_share_audit(self, share_code: str) -> Dict[str, Any]:
        """检查分享审核状态"""
        url = f"{self.BASE_URL}/share/shareinfo"
        params = {"share_code": share_code}
        resp = self.client.get(url, params=params)
        return resp.json()
    
    def delete_files(self, file_ids: List[str]) -> Dict[str, Any]:
        """删除文件"""
        url = f"{self.BASE_URL}/rb/delete"
        data = {
            "fid[]": file_ids,
            "ignore_warn": "1"
        }
        resp = self.client.post(url, data=data)
        return resp.json()
    
    def get_file_play_url(self, pickcode: str) -> Dict[str, Any]:
        """获取文件播放地址（web 端旧通道，部分账号/体积受限）"""
        url = f"{self.PRO_API_URL}/app/chrome/downurl"
        data = {
            "method": "GetDownUrl",
            "pickcode": pickcode
        }
        resp = self.client.post(url, data=data)
        return resp.json()

    def _user_id(self) -> str:
        """从 Cookie 的 UID 段解析数字 user_id（UID=12345_A1_...）"""
        m = re.search(r"UID=(\d+)", self.cookies or "")
        return m.group(1) if m else ""

    def get_video_stream_url(self, pickcode: str) -> Dict[str, Any]:
        """取播放直链（多端点兜底，2026-09 实测协议）：

        ① web 端 POST proapi.115.com/app/chrome/downurl（老端点，部分账号仍可用）
        ② 失败则走 app 端 POST proapi.115.com/android/2.0/ufile/download，
           body 必须 m115 RSA 加密 {"pick_code":..,"user_id":..}，响应 data 也是密文。
           注意端点是 **download** 不是 downurl（downurl 已下线，恒 404 errno 980006）。

        返回 {"url": 直链, "endpoint": "web"|"m115"}；全部失败抛 RuntimeError。
        """
        # ① web 老通道
        try:
            r = self.get_file_play_url(pickcode)
            if r.get("state"):
                url = self._extract_url_from_downurl(r)
                if url:
                    return {"url": url, "endpoint": "web"}
        except Exception:
            pass

        # ② m115 加密通道
        from m115_crypto import m115_encrypt, m115_decrypt
        payload = {"pick_code": str(pickcode), "user_id": int(self._user_id() or 0)}
        enc = m115_encrypt(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
        resp = self.client.post(
            f"{self.PRO_API_URL}/android/2.0/ufile/download",
            data={"data": enc},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(f"115 取直链失败：非 JSON 响应（HTTP {resp.status_code}）")
        if not data.get("state"):
            err = (data.get("error") or data.get("msg") or "").strip()
            raise RuntimeError(f"115 取直链失败（m115 通道）：{err or data.get('errno') or '未知错误'}")
        raw = data.get("data")
        obj: Dict[str, Any] = {}
        if isinstance(raw, str) and raw:
            try:
                obj = json.loads(m115_decrypt(raw).decode("utf-8", "replace"))
            except Exception:
                obj = {}
        elif isinstance(raw, dict):
            obj = raw
        url = ""
        u = obj.get("url")
        url = u.get("url") if isinstance(u, dict) else str(u or "")
        if not url:
            url = str(obj.get("redirect_url") or obj.get("download_url") or "")
        if not url:
            raise RuntimeError("115 未返回播放地址（接口响应正常但无 url）")
        if not _cdn_url_signature_ok(url):
            raise RuntimeError("115 返回的直链签名格式异常（d= 段被填充），拒绝使用")
        return {"url": url, "endpoint": "m115"}

    @staticmethod
    def _extract_url_from_downurl(result: Dict[str, Any]) -> str:
        """从 downurl 类响应中尽力提取直链（结构多样）。"""
        data = result.get("data") or {}
        if isinstance(data, dict):
            for v in data.values():
                if isinstance(v, dict):
                    u = v.get("url", {})
                    if isinstance(u, dict) and u.get("url"):
                        return str(u["url"])
                    if isinstance(u, str) and u:
                        return u
        return ""
    
    def create_directory(self, name: str, parent_cid: str = "0") -> Dict[str, Any]:
        """创建目录"""
        url = f"{self.BASE_URL}/files/add"
        data = {
            "cname": name,
            "pid": parent_cid
        }
        resp = self.client.post(url, data=data)
        return resp.json()
    
    @staticmethod
    def _normalize_proapi_item(raw: Dict[str, Any]) -> Dict[str, Any]:
        """把 proapi ufile/files 的条目归一化成 webapi /files 的字段风格。

        proapi → webapi 字段对照：
            fn  → n      （文件名）
            fs  → s      （大小）
            sha1→ sha    （sha1）
            fc  → 目录判定（"0"=目录 "1"=文件），目录的 fid 即 cid
        目录条目按 webapi 语义补 cid、去掉 fid；文件条目补 is_directory=0。
        """
        item: Dict[str, Any] = dict(raw)
        if "n" not in item and "fn" in item:
            item["n"] = item["fn"]
        if "s" not in item and "fs" in item:
            item["s"] = item["fs"]
        if "sha" not in item and "sha1" in item:
            item["sha"] = item["sha1"]
        is_dir = str(item.get("fc", "")) == "0"
        item["is_directory"] = 1 if is_dir else 0
        if is_dir:
            item["cid"] = str(item.get("fid") or item.get("cid") or "")
            item.pop("fid", None)
        else:
            item["fid"] = str(item.get("fid") or "")
        return item

    @staticmethod
    def _normalize_update_item(raw: Dict[str, Any]) -> Dict[str, Any]:
        """把 `android/files/update` 的条目归一化成 webapi /files 的字段风格。

        字段对照：
            file_name  → n   （文件名）
            file_size  → s   （大小）
            sha1       → sha
            file_category "0"=目录 "1"=文件；目录的 category_id 即 cid，
                          目录名在 category_name（不是 file_name）
        """
        item: Dict[str, Any] = dict(raw)
        is_dir = str(item.get("file_category", "")) == "0"
        if "n" not in item:
            if is_dir and item.get("category_name"):
                item["n"] = item["category_name"]
            elif "file_name" in item:
                item["n"] = item["file_name"]
        if "s" not in item and "file_size" in item:
            item["s"] = item["file_size"]
        if "sha" not in item and "sha1" in item:
            item["sha"] = item["sha1"]
        item["is_directory"] = 1 if is_dir else 0
        if is_dir:
            item["cid"] = str(item.get("category_id") or "")
            item.pop("fid", None)
        else:
            item["fid"] = str(item.get("file_id") or "")
        return item

    def list_files(self, cid: str = "0", offset: int = 0, limit: int = 100) -> Dict[str, Any]:
        """列出文件（返回 webapi /files 风格：{state, count, data:[...]}）。

        注意（2026-11-30 实测）：所有列目录的老端点都已下线（HTTP 405）：
            GET webapi.115.com/files
            GET proapi.115.com/android/2.0/ufile/files
            POST 同上两个
        现役可用端点只有：
            GET proapi.115.com/android/files/update
                ?cid=&offset=&limit=&show_dir=1&aid=1&cur=1
        返回 {state, count, data:[...]}，字段名与 webapi 不同，
        由 _normalize_update_item 归一化后再返回，
        下游（scan_videos / _ensure_dir / _top_ids / /api/directories）无需改动。
        """
        url = f"{self.PRO_API_URL}/android/files/update"
        params = {
            "cid": cid,
            "offset": offset,
            "limit": limit,
            "show_dir": 1,
            "aid": 1,
            "cur": 1,
        }
        resp = self.client.get(url, params=params)
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if payload.get("state"):
            raw = payload.get("data") or []
            data = [self._normalize_update_item(it) for it in raw if isinstance(it, dict)]
            return {
                "state": True,
                "count": payload.get("count", len(data)),
                "data": data,
            }
        # 主端点异常时退回老端点（万一 115 恢复）
        try:
            wb = self.client.get(f"{self.BASE_URL}/files", params={
                "cid": cid, "offset": offset, "limit": limit, "show_dir": "1"})
            wbj = wb.json()
            if wbj.get("state"):
                return wbj
        except Exception:
            pass
        return {"state": False, "error": payload.get("error") or "列目录失败",
                "errno": payload.get("errno"), "data": []}

    def list_all_files(self, cid: str = "0") -> List[Dict[str, Any]]:
        """拉取某目录下全部文件与目录（自动翻页）。"""
        all_items: List[Dict[str, Any]] = []
        offset = 0
        limit = 100
        while True:
            r = self.list_files(cid=cid, offset=offset, limit=limit)
            if not r.get("state"):
                break
            data = r.get("data") or []
            if not isinstance(data, list) or not data:
                break
            all_items.extend(data)
            total = r.get("count")
            if isinstance(total, int) and offset + len(data) >= total:
                break
            if len(data) < limit:
                break
            offset += len(data)
        return all_items

    def list_my_shares(self, offset: int = 0, limit: int = 100) -> Dict[str, Any]:
        """列出当前账号的链接分享（对应网页「我的分享」）。

        端点：GET proapi.115.com/android/2.0/share/slist?user_id=<uid>&offset=&limit=
        返回顶层结构 {state, count, list:[...]}, list 元素关键字段：
          share_code / share_title / share_state(1正常 6违规 7已过期) /
          have_vio_file(1=内含违规文件) / snap_id / create_time

        注意（2026-11-30 实测）：**必须用 proapi 端点**，webapi 的 /share/slist
        不返回 have_vio_file 字段 —— 用 webapi 时违规监控永远扫不到任何违规分享
        （share_state 全是 1，have_vio_file 字段整个不存在）。proapi 的 share_state
        是字符串，故按字符串取值并补 share_state_text。
        """
        url = f"{self.PRO_API_URL}/android/2.0/share/slist"
        params = {"user_id": self._user_id(), "offset": offset, "limit": limit}
        try:
            resp = self.client.get(url, params=params)
            data = resp.json()
        except Exception as e:
            logger.warning(f"proapi share/slist 请求失败: {e!r}")
            return {"state": False, "error": str(e)}
        if not data.get("state"):
            # proapi 挂了退回 webapi（但 webapi 无 have_vio_file）
            try:
                resp = self.client.get(f"{self.BASE_URL}/share/slist", params=params)
                return resp.json()
            except ValueError:
                return {"state": False, "error": resp.text[:200]}
        for s in data.get("list") or []:
            if not isinstance(s, dict):
                continue
            st = str(s.get("share_state") or "")
            if int(s.get("have_vio_file") or 0) == 1:
                # APP「链接分享」页把内含违规文件的分享标红「违规」，
                # 此时 share_state 仍是 1（正常）。只改展示文案，share_state 保持原值
                # （state_counts 统计要用真值，清理判定另有 have_vio_file 分支）。
                s["share_state_text"] = "违规"
            elif s.get("share_state_text") is None:
                s["share_state_text"] = {"1": "正常", "6": "违规", "7": "已过期"}.get(st, st)
        return data

    def list_all_my_shares(self) -> List[Dict[str, Any]]:
        """分页拉取账号全部历史分享。"""
        all_shares: List[Dict[str, Any]] = []
        offset = 0
        limit = 100
        while True:
            r = self.list_my_shares(offset=offset, limit=limit)
            if not r.get("state"):
                break
            lst = r.get("list") or []
            if not isinstance(lst, list) or not lst:
                break
            all_shares.extend(lst)
            if len(lst) < limit:
                break
            offset += limit
        return all_shares

    def rename_file(self, file_id: str, new_name: str) -> Dict[str, Any]:
        """重命名文件或目录（实测参数格式来自 115driver）。"""
        url = f"{self.BASE_URL}/files/batch_rename"
        data = {
            "fid": str(file_id),
            "file_name": new_name,
            f"files_new_name[{file_id}]": new_name,
        }
        resp = self.client.post(url, data=data)
        return resp.json()

    def move_file(self, target_cid: str, file_ids: List[str]) -> Dict[str, Any]:
        """把文件/目录移动到目标目录 pid 下。"""
        url = f"{self.BASE_URL}/files/move"
        data = {"pid": str(target_cid)}
        for i, fid in enumerate(file_ids):
            data[f"fid[{i}]"] = str(fid)
        resp = self.client.post(url, data=data)
        return resp.json()

    def get_cid_by_path(self, path: str) -> Dict[str, Any]:
        """按路径取目录 cid：GET /files/getid?path=/xxx/yyy -> {state, data:{cid}}"""
        url = f"{self.BASE_URL}/files/getid"
        resp = self.client.get(url, params={"path": path})
        return resp.json()

    def upload_file(self, local_path: str, target_cid: str,
                    filename: Optional[str] = None) -> Dict[str, Any]:
        """上传本地文件到 115 指定目录。

        现代 115 上传走阿里云 OSS + ECDH-AES 加密，本项目不自己实现，
        桥接 pip 包 p115client（含 p115oss/p115cipher，已实现全套加密）。
        用本实例已登录的 cookies 构造一个临时 p115client.P115Client 调用，
        不与本实例的 httpx 会话抢用同一条连接。

        :return: p115client 的响应，成功时含 data.file_id / data.pick_code；
                 失败时 state=False。异常向上抛。
        """
        import p115client as _p115pkg  # 延迟导入，避免未安装时影响其余功能
        if not self.cookies:
            raise RuntimeError("115 未登录，无法上传")
        up_client = _p115pkg.P115Client(self.cookies)
        resp = up_client.upload_file(
            local_path,
            pid=target_cid,
            filename=filename or Path(local_path).name,
        )
        if isinstance(resp, dict) and not resp.get("state"):
            logger.warning("115 上传失败: %s", resp)
        return resp

    # ---------- 云下载（离线下载）----------
    # 桥接 p115client 的 clouddownload_* 接口（延迟导入，照 upload_file 范式）。
    # 所有方法返回统一结构，绝不把 115 的 HTML/异常抛给调用方：
    #   {"ok": bool, "errno": int|None, "message": str, "raw": Any}
    # 磁力补集的状态机靠 ok + raw 里的任务字段推进。

    @staticmethod
    def _cloud_json(resp: Any) -> Dict[str, Any]:
        """把 p115client 的云下载响应归一化成 {"ok","errno","message","raw"}。"""
        if isinstance(resp, str):
            text = resp.strip()
            if not text:
                return {"ok": False, "errno": None, "message": "115 返回空响应", "raw": resp}
            if text.lstrip()[:1] == "<":
                return {"ok": False, "errno": None,
                        "message": "115 返回 HTML（风控或登录态失效）", "raw": resp[:200]}
            try:
                resp = json.loads(text)
            except ValueError:
                return {"ok": False, "errno": None,
                        "message": f"115 返回非 JSON：{text[:100]}", "raw": resp[:200]}
        if not isinstance(resp, dict):
            return {"ok": False, "errno": None,
                    "message": f"115 返回类型异常：{type(resp).__name__}", "raw": resp}
        errno = resp.get("errno")
        if errno is None:
            errno = resp.get("errcode")
        try:
            errno = int(errno) if errno is not None else None
        except (TypeError, ValueError):
            errno = None
        state = resp.get("state")
        if state is None:
            state = resp.get("success")
        ok = bool(state) if state is not None else False
        if errno not in (None, 0):
            ok = False
        msg = str(resp.get("message") or resp.get("msg") or resp.get("error")
                  or resp.get("error_msg") or "")
        if not msg:
            inner = resp.get("data")
            if isinstance(inner, dict):
                msg = str(inner.get("error_msg") or inner.get("message")
                          or inner.get("msg") or "")
        return {"ok": ok, "errno": errno, "message": msg, "raw": resp}

    def _cloud_client(self):
        """构造临时的 p115client 实例（不抢本实例 httpx 会话）。"""
        import p115client as _p115pkg  # 延迟导入，未安装时不影响其余功能
        if not self.cookies:
            raise RuntimeError("115 未登录，无法操作云下载")
        return _p115pkg.P115Client(self.cookies)

    def cloud_download_add_url(self, magnet: str, wp_path_id: str,
                               savepath: str = "") -> Dict[str, Any]:
        """添加一条云下载任务（磁力/HTTP/FTP 均可，这里只用于磁力）。

        :param wp_path_id: 保存目录 cid；空串表示用 115 默认目录
        :return: _cloud_json 结构；"任务已存在" 由调用方按 raw 判定为幂等成功
        """
        try:
            c = self._cloud_client()
            payload: Dict[str, Any] = {"url[0]": str(magnet or "").strip()}
            if wp_path_id:
                payload["wp_path_id"] = str(wp_path_id)
            if savepath:
                payload["savepath"] = str(savepath)
            return self._cloud_json(c.clouddownload_task_add_urls(payload))
        except Exception as e:
            logger.warning("云下载添加任务失败: %s", e)
            return {"ok": False, "errno": None, "message": f"添加云下载任务异常: {e}", "raw": None}

    def cloud_download_task_list(self, page: int = 1, page_size: int = 30,
                                 stat: int = 0) -> Dict[str, Any]:
        """云下载任务列表。

        :param stat: <=0 全部；1-9 已失败；10-11 已完成；12 进行中
        """
        try:
            c = self._cloud_client()
            return self._cloud_json(c.clouddownload_task_list(
                {"page": int(page), "page_size": int(page_size), "stat": int(stat)}))
        except Exception as e:
            logger.warning("云下载任务列表失败: %s", e)
            return {"ok": False, "errno": None, "message": f"查询云下载任务异常: {e}", "raw": None}

    def cloud_download_task(self, info_hash: str) -> Dict[str, Any]:
        """按 info_hash 查单个云下载任务。"""
        try:
            c = self._cloud_client()
            return self._cloud_json(c.clouddownload_task(
                {"info_hash": str(info_hash or "").strip()}))
        except Exception as e:
            logger.warning("云下载任务查询失败: %s", e)
            return {"ok": False, "errno": None, "message": f"查询云下载任务异常: {e}", "raw": None}

    def cloud_download_quota(self) -> Dict[str, Any]:
        """云下载配额信息（简略）。"""
        try:
            c = self._cloud_client()
            return self._cloud_json(c.clouddownload_quota_info())
        except Exception as e:
            logger.warning("云下载配额查询失败: %s", e)
            return {"ok": False, "errno": None, "message": f"查询云下载配额异常: {e}", "raw": None}

    @staticmethod
    def cloud_task_status(resp: Dict[str, Any]) -> Dict[str, Any]:
        """解析云下载任务的完成语义（实测优先用语义字段，不信裸数字）。

        115 ac=get_user_task 实测返回（2026-12-03）：
            成功：{"status":1,"percentDone":100,"display_status":"finished",
                   "status_text":"下载成功","file_id":...,"size":...,"name":...}
        失败/进行中的数字含义在不同接口不一致，因此这里以
        display_status / status_text / percentDone 为主，数字仅做兜底。

        :return: {"state": "done"|"failed"|"running"|"unknown",
                  "percent": int, "text": str, "stat": int|None}
        """
        if not isinstance(resp, dict):
            return {"state": "unknown", "percent": 0, "text": "", "stat": None}
        raw = resp.get("raw") if isinstance(resp.get("raw"), dict) else resp
        if not isinstance(raw, dict):
            return {"state": "unknown", "percent": 0, "text": "", "stat": None}
        data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        if not isinstance(data, dict):
            return {"state": "unknown", "percent": 0, "text": "", "stat": None}

        text = str(data.get("status_text") or data.get("message") or "")
        display = str(data.get("display_status") or "").lower()
        try:
            percent = int(float(data.get("percentDone") or data.get("percent")
                                 or data.get("display_percent") or 0))
        except (TypeError, ValueError):
            percent = 0
        stat = None
        for key in ("status", "stat", "task_status"):
            v = data.get(key)
            if v is None:
                continue
            try:
                stat = int(v)
                break
            except (TypeError, ValueError):
                continue

        state = "unknown"
        if display in ("finished", "success", "completed", "done"):
            state = "done"
        elif display in ("failed", "error", "fail"):
            state = "failed"
        elif display in ("downloading", "running", "pending", "waiting"):
            state = "running"
        elif "成功" in text or "完成" in text:
            state = "done"
        elif "失败" in text or "错误" in text:
            state = "failed"
        elif percent >= 100:
            state = "done"
        elif stat is not None:
            # 数字兜底：实测 1 = 成功；进行中为 0/12；失败多为 >=2 的其它值
            if stat == 1:
                state = "done"
            elif stat in (0, 12):
                state = "running"
            else:
                state = "failed"
        return {"state": state, "percent": percent, "text": text, "stat": stat}

    @staticmethod
    def cloud_task_file(resp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """从云下载任务响应里提取文件信息 {file_id, name, size}（可能为空）。"""
        if not isinstance(resp, dict):
            return None
        raw = resp.get("raw") if isinstance(resp.get("raw"), dict) else resp
        if not isinstance(raw, dict):
            return None
        data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        if not isinstance(data, dict):
            return None
        fid = data.get("file_id") or data.get("fileid") or data.get("fid")
        name = data.get("file_name") or data.get("name") or data.get("n")
        size = data.get("file_size") or data.get("size") or data.get("s") or 0
        if not fid and not name:
            return None
        return {"file_id": str(fid) if fid else "", "name": str(name or ""),
                "size": int(size or 0)}

    @staticmethod
    def clear_user_key_cache():
        """清掉 p115client 本地缓存的 user_key。

        user_key 缓存在 ~/.p115client.cache.d/userkey_stable_points.json，
        p115client 的 user_key 是 @locked_cacheproperty：缓存命中就直接用，
        只有 KeyError 才重新向服务端拉取。上传接口偶发 401 时清一次缓存，
        下次重试就会取新的 key。
        """
        try:
            from p115client.util import UID_TO_USER_KEY
            uid = None
            for k in list(UID_TO_USER_KEY.keys()):
                uid = k
            if uid is not None:
                UID_TO_USER_KEY.discard([uid])
                logger.info("已清除 115 user_key 缓存: %s", uid)
        except Exception:
            logger.warning("清除 user_key 缓存失败", exc_info=True)

    def get_share_download_url(self, share_code: str, receive_code: str,
                                file_id: str) -> str:
        """对分享内文件直取下载/播放直链，**无需转存**。

        关键点：不调 /share/receive，因此不会撞 errno 4200045（文件已接收）——
        即使源文件已从自己网盘删除，只要分享（my_share_code）没被审核取消，
        就能用这条接口拿到带时效的直链（?t=过期时间戳），播放必须每次动态取。

        桥接 pip 包 p115client，用本实例已登录 cookies 构造临时实例调用，
        不抢本会话连接。

        ⚠️ 端点选择（2026-11-30 实测）：115 风控（errno 4200041「你已被限制接收」）
        是**按端点分别限流**的——同一时刻 web/desktop/chrome 端点被限，
        但 android/ios 端点仍能正常返回直链且签名正确（d=vip-xxx--1-0，可 206 播放）。
        所以这里按 android → ios → chrome → web 的顺序逐个试，拿到直链就返回。
        另外 990001「登陆超时」是瞬时误报，重试一次通常就好了。

        :return: 直链 URL 字符串；失败抛异常。
        """
        import p115client as _p115pkg  # 延迟导入，未安装时不影响其余功能
        if not self.cookies:
            raise RuntimeError("115 未登录，无法取分享直链")
        up_client = _p115pkg.P115Client(self.cookies)
        share_url = f"https://115.com/s/{share_code}?password={receive_code or ''}"
        last_err: Optional[Exception] = None
        for app in ("android", "ios", "chrome", "web"):
            for attempt in (0, 1):
                try:
                    url = up_client.share_download_url(str(file_id), share_url=share_url, app=app)
                    # P115URL 是 str 子类，str() 即直链；也兼容 dict 返回
                    out = str(url) if not isinstance(url, dict) else str(url.get("url") or "")
                    if out and out.startswith("http"):
                        return out
                    last_err = RuntimeError(f"share/downurl({app}) 未返回有效直链: {url!r}")
                except Exception as e:
                    last_err = e
                    msg = str(e)
                    # 990001 登陆超时：瞬时误报，重试一次
                    if "990001" in msg and attempt == 0:
                        time.sleep(1.5)
                        continue
                    break
        raise RuntimeError(f"share/downurl 全部端点失败: {last_err}")

    def get_own_file_url(self, file_id: str, user_agent: Optional[str] = None) -> str:
        """取**自己网盘**里某个文件的直链（不依赖任何分享）。

        这是「分享被审核取消、但文件还在自己网盘里」时的兜底通道——
        不用建分享（建分享接口会被风控 errno 4200040），直接按 fid 取直链。

        ⚠️ UA 绑定（2026-11-30 实测，重要）：
           自有直链的签名段 ``d=vip-<uid>-<pickcode>-1-0`` 带 pickcode，
           且 CDN 会校验 **请求 UA 必须与签名时一致**（URL 里 f=1）。
           用别的 UA 请求 → 403 Forbidden。
           所以这里必须用**播放器请求本服务时带的那个 User-Agent** 去签名，
           播放器随后用同一 UA 请求 CDN 才匹配得上。
           （实测 VLC/3.0.20、Lavf/58.76.1、Emby/3.4.7.0 均可 206。）

           对比 share/downurl 的直链是 ``d=vip-<uid>--1-0``（中间为空）、
           ``f=`` 为空 → 不绑 UA，跨 UA 都能 206。这是分享通道更省事的原因。

        :param file_id: 自己网盘里的文件 fid
        :param user_agent: 播放器 UA；为空则用默认（此时直链只对默认 UA 有效）
        :return: 直链 URL；失败抛异常。
        """
        import p115client as _p115pkg
        if not self.cookies:
            raise RuntimeError("115 未登录，无法取文件直链")
        fid = str(file_id).strip()
        if not fid:
            raise RuntimeError("缺少文件 fid")
        ua = user_agent or USER_AGENT
        last_err: Optional[Exception] = None
        for app in ("os_windows", "web", "android", "ios", "chrome"):
            try:
                up_client = _p115pkg.P115Client(self.cookies)
                pickcode = up_client.to_pickcode(fid)
                url = up_client.download_url(pickcode, app=app, user_agent=ua)
                out = str(url)
                if out and out.startswith("http"):
                    return out
                last_err = RuntimeError(f"ufile/downurl({app}) 未返回有效直链: {url!r}")
            except Exception as e:
                last_err = e
                msg = str(e)
                # 990001 登陆超时：瞬时误报，重试一次
                if "990001" in msg:
                    time.sleep(1.5)
                    continue
                break
        raise RuntimeError(f"自有文件直链全部端点失败: {last_err}")


def generate_qrcode_base64(image_bytes: bytes) -> str:
    """将二维码图片转换为base64"""
    return base64.b64encode(image_bytes).decode()


def extract_115_links_from_text(text: str) -> List[Tuple[str, str, str]]:
    """从文本中提取所有115分享链接
    返回: [(完整链接, share_code, receive_code), ...]
    """
    links = []
    
    # 匹配各种格式
    patterns = [
        (r'https?://115\.com/s/[a-zA-Z0-9]+(?:\?password=[a-zA-Z0-9]+)?', None),
        (r'https?://115\.com/lb/[a-zA-Z0-9]+', None),
        (r'115\.com/s/([a-zA-Z0-9]+)[^\n]*?(?:密码|提取码|receive_code)[：:\s]*([a-zA-Z0-9]+)', None),
    ]
    
    # 先提取完整链接
    url_pattern = r'https?://(?:115\.com|115cdn\.com|anxia\.com)/s/[a-zA-Z0-9]+(?:\?password=[a-zA-Z0-9]+)?'
    for match in re.finditer(url_pattern, text):
        url = match.group(0)
        
        # 尝试提取密码
        # 在链接周围查找密码信息
        context_start = max(0, match.start() - 50)
        context_end = min(len(text), match.end() + 50)
        context = text[context_start:context_end]
        
        receive_code = None
        # 查找密码
        pwd_patterns = [
            r'(?:密码|提取码|receive_code|password)[：:\s]*([a-zA-Z0-9]{4,})',
            r'\?password=([a-zA-Z0-9]+)',
        ]
        
        for pwd_pattern in pwd_patterns:
            pwd_match = re.search(pwd_pattern, context, re.IGNORECASE)
            if pwd_match:
                receive_code = pwd_match.group(1)
                break
        
        # 解析链接
        share_code_match = re.search(r'/s/([a-zA-Z0-9]+)', url)
        if share_code_match:
            share_code = share_code_match.group(1)
            # 从URL中提取密码
            if not receive_code:
                pwd_match = re.search(r'[?&]password=([a-zA-Z0-9]+)', url)
                if pwd_match:
                    receive_code = pwd_match.group(1)
            links.append((url, share_code, receive_code))
    
    return links
