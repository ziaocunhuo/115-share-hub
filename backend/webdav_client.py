"""
WebDAV 客户端 —— 连接外部 WebDAV 服务器（NAS / OpenList / Alist 等）浏览管理文件。

仅依赖 httpx + 标准库。支持：测试连接、列目录（PROPFIND Depth:1）、
下载（流式）、上传、删除、建目录、重命名/移动。
"""
import base64
import re
from typing import Dict, Any, List, Optional
from urllib.parse import quote, unquote

import httpx


def _href_decode(href: str) -> str:
    return unquote(href)


def _xml_text(xml: str, tag: str) -> str:
    m = re.search(f"<(?:[A-Za-z0-9]+:)?{tag}[^>]*>(.*?)</(?:[A-Za-z0-9]+:)?{tag}>", xml, re.S)
    return m.group(1).strip() if m else ""


def parse_propfind(xml_text: str) -> List[Dict[str, Any]]:
    """解析 PROPFIND multistatus 响应（容忍命名空间差异，够用即可）。"""
    items: List[Dict[str, Any]] = []
    for resp_m in re.finditer(r"<(?:[A-Za-z0-9]+:)?response[^>]*>(.*?)</(?:[A-Za-z0-9]+:)?response>", xml_text, re.S):
        block = resp_m.group(1)
        href = _href_decode(_xml_text(block, "href"))
        if not href:
            continue
        is_dir = "<(?:[A-Za-z0-9]+:)?collection" in block or "<collection" in block
        size = int(_xml_text(block, "getcontentlength") or 0)
        modified = _xml_text(block, "getlastmodified")
        name = href.rstrip("/").rsplit("/", 1)[-1]
        items.append({
            "name": name,
            "href": href,
            "is_dir": is_dir,
            "size": size,
            "modified": modified,
        })
    return items


class WebDAVClient:
    def __init__(self, url: str, username: str = "", password: str = "", timeout: float = 30.0):
        self.base_url = url.rstrip("/") + "/"
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode()
        self.auth_header = f"Basic {token}"
        self.timeout = timeout

    def _url(self, path: str) -> str:
        path = (path or "/").lstrip("/")
        return self.base_url + quote(path)

    def _headers(self, extra: Optional[Dict] = None) -> Dict[str, str]:
        h = {"Authorization": self.auth_header}
        if extra:
            h.update(extra)
        return h

    def request(self, method: str, path: str = "", **kwargs) -> httpx.Response:
        headers = kwargs.pop("headers", None) or self._headers()
        with httpx.Client(timeout=self.timeout, follow_redirects=True) as client:
            return client.request(method, self._url(path), headers=headers, **kwargs)

    # ---------- 高层操作 ----------

    def test(self) -> Dict[str, Any]:
        try:
            resp = self.request("PROPFIND", "/", headers=self._headers({"Depth": "0"}))
            if resp.status_code in (200, 207):
                return {"success": True, "message": "连接成功"}
            if resp.status_code in (401, 403):
                return {"success": False, "message": "认证失败（401/403），检查账号密码"}
            return {"success": False, "message": f"服务器返回 {resp.status_code}"}
        except Exception as e:
            return {"success": False, "message": f"连接失败: {e}"}

    def list_dir(self, path: str = "/") -> List[Dict[str, Any]]:
        resp = self.request("PROPFIND", path, headers=self._headers({"Depth": "1"}))
        if resp.status_code not in (200, 207):
            raise RuntimeError(f"列目录失败: HTTP {resp.status_code}")
        items = parse_propfind(resp.text)
        # 第一项通常是目录本身，剔除
        base = "/" + (path or "").strip("/") 
        items = [it for it in items if it["href"].rstrip("/") != self._url(path).rstrip("/")]
        items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
        return items

    def download_stream(self, path: str):
        """流式下载，返回 httpx 响应（供 FastAPI StreamingResponse 转发）。"""
        return self.request("GET", path)

    def upload(self, path: str, data: bytes) -> bool:
        resp = self.request("PUT", path, content=data)
        return resp.status_code in (200, 201, 204)

    def delete(self, path: str) -> bool:
        resp = self.request("DELETE", path)
        return resp.status_code in (200, 204, 404)

    def mkdir(self, path: str) -> bool:
        resp = self.request("MKCOL", path)
        return resp.status_code in (200, 201, 405)  # 405=已存在

    def move(self, src: str, dst: str) -> bool:
        resp = self.request("MOVE", src, headers=self._headers({
            "Destination": self._url(dst), "Overwrite": "T"}))
        return resp.status_code in (200, 201, 204)
