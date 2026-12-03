"""
QQ 机器人（QQ 开放平台官方机器人）—— 远程下达指令。

协议要点（实测 + 官方文档核对）：
  · 扫码绑定
      POST https://q.qq.com/lite/create_bind_task   body {"key": base64(32字节随机)}
        → data.task_id
      二维码内容 = https://q.qq.com/qqbot/openclaw/connect.html?task_id=...&source=115sharehub&_wv=2
      POST https://q.qq.com/lite/poll_bind_result    body {"task_id": ...}
        → data.status: 0=无 1=待扫码/待确认 2=完成 3=过期
        → data.bot_appid / data.bot_encrypt_secret / data.user_openid
      ⚠️ bot_encrypt_secret 是 **AES-256-GCM 密文**，
         key = base64decode(建任务时那个 32 字节 key)，密文前 12 字节是 nonce、
         末 16 字节是 tag。用错 key 会 tag 校验失败（必须显式报错，不能吞）。
  · 拿 access_token
      POST https://bots.qq.com/app/getAppAccessToken  body {"appId","clientSecret"}
        → {"access_token", "expires_in"}（7200 秒）
  · 网关
      GET https://api.sgroup.qq.com/gateway → {"url": "wss://..."}
      反向 WebSocket 连接，标准 op 流程：
        op=10 Hello  → 发 op=2 Identify {"token":..., "intents": 33554432, "shard":[0,1]}
        op=0  Dispatch → t = C2C_MESSAGE_CREATE / GROUP_AT_MESSAGE_CREATE
        op=1  Heartbeat → 回 op=1
        op=11 HeartbeatACK
      intents: 1<<25 = GROUP_AND_C2C（收群@ + 私聊），再加 1<<26 收按钮交互。
  · 发消息
      Header 是 **Authorization: QQBot {token}**（不是 Bearer！）
      私聊 POST https://api.sgroup.qq.com/v2/users/{user_openid}/messages
      群聊 POST https://api.sgroup.qq.com/v2/groups/{group_openid}/messages
      body {"content": "...", "msg_type": 0, "msg_seq": 1}
  · 被动回复（官方文档「频率与时效规则」）
      被动消息 = **携带 msg_id** 对用户消息的回复；msg_id 取事件里的 d.id。
      有效期 60 分钟，每条消息可回复次数：单聊 4 次 / 群聊 5 次（机器人是该群管理员时 50 次）。
      「相同的 msg_id + msg_seq 重复发送会失败，可递增 msg_seq 实现对同一消息的多次回复」
        → 每条 msg_id 单独维护一个递增的 msg_seq 计数。
      没有 msg_id 的（主动消息，如测试消息）走主动消息配额，不能算被动回复次数。

为什么用 WebSocket 而不是 Webhook：Webhook 回调要 Ed25519 验签，本机没有
cryptography / pynacl，装依赖不划算；反向 WebSocket 不需要验签。
"""
import asyncio
import base64
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from database import SettingsModel

logger = logging.getLogger(__name__)

# ---- 常量 ----
QQ_BIND_CREATE_URL = "https://q.qq.com/lite/create_bind_task"
QQ_BIND_POLL_URL = "https://q.qq.com/lite/poll_bind_result"
QQ_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
QQ_GATEWAY_URL = "https://api.sgroup.qq.com/gateway"
QQ_API_BASE = "https://api.sgroup.qq.com"

INTENT_GROUP_AND_C2C = 1 << 25   # 群@ + 私聊
INTENT_BUTTON = 1 << 26          # 按钮交互

# 被动回复频控（官方文档「频率与时效规则」）
#   有效期 60 分钟；每条**用户消息**（msg_id）可回复次数：单聊 4 次 / 群聊 5 次
REPLY_WINDOW = 3600
REPLY_MAX_C2C = 4
REPLY_MAX_GROUP = 5

# 设置项 key
K_APPID = "qq_bot_appid"
K_SECRET = "qq_bot_secret"
K_OWNER = "qq_user_openid"
K_STATUS = "qq_bot_status"
K_TASK = "qq_bind_task"

# 网关重连退避
_RECONNECT_DELAYS = (5, 10, 30, 60)


def _status_store() -> Dict[str, Any]:
    """读持久化的连接状态。"""
    raw = SettingsModel.get(K_STATUS, "") or ""
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    data.setdefault("connected", False)
    data.setdefault("last_error", "")
    data.setdefault("last_message_at", "")
    data.setdefault("owner_openid", "")
    data.setdefault("bot_appid", "")
    return data


def _save_status(**kwargs):
    st = _status_store()
    st.update(kwargs)
    SettingsModel.set(K_STATUS, json.dumps(st, ensure_ascii=False))
    return st


def get_status() -> Dict[str, Any]:
    """给前端看的状态。"""
    st = _status_store()
    appid = SettingsModel.get(K_APPID, "") or ""
    owner = SettingsModel.get(K_OWNER, "") or ""
    st["bound"] = bool(appid and SettingsModel.get(K_SECRET, ""))
    st["bot_appid"] = appid
    st["owner_openid"] = owner
    return st


def is_bound() -> bool:
    return bool(SettingsModel.get(K_APPID, "") and SettingsModel.get(K_SECRET, ""))


# ---------------------------------------------------------------------------
# 扫码绑定
# ---------------------------------------------------------------------------

async def create_bind_task() -> Dict[str, Any]:
    """建一个绑定任务，生成二维码 data URL。"""
    key = base64.b64encode(os.urandom(32)).decode()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(QQ_BIND_CREATE_URL, json={"key": key})
        resp.raise_for_status()
        data = resp.json()
    if data.get("retcode") != 0:
        raise RuntimeError(f"创建绑定任务失败: {data.get('msg') or data}")
    task_id = (data.get("data") or {}).get("task_id")
    if not task_id:
        raise RuntimeError("创建绑定任务未返回 task_id")
    # key 必须留到解密时用 —— 落 settings（同一个进程内用）
    SettingsModel.set(K_TASK, json.dumps({"task_id": task_id, "key": key}))
    qr_url = (f"https://q.qq.com/qqbot/openclaw/connect.html?task_id={task_id}"
              f"&source=115sharehub&_wv=2")
    return {"task_id": task_id, "qrcode": _qrcode_data_url(qr_url), "qr_url": qr_url}


def _qrcode_data_url(text: str) -> str:
    """用 qrcode 库生成 PNG data URL。"""
    try:
        import qrcode
        import io
        img = qrcode.make(text)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as e:
        logger.exception("生成二维码失败")
        raise RuntimeError(f"生成二维码失败: {e}")


def _decrypt_secret(enc_b64: str, key_b64: str) -> str:
    """解密 bot_encrypt_secret（AES-256-GCM）。

    密文结构：nonce(12) + ciphertext + tag(16)，key 是建任务时的 base64(32字节)。
    """
    try:
        from Crypto.Cipher import AES
    except Exception as e:
        raise RuntimeError(f"缺少 pycryptodome 依赖: {e}")
    try:
        key = base64.b64decode(key_b64)
        raw = base64.b64decode(enc_b64)
    except Exception as e:
        raise RuntimeError(f"凭据 base64 解码失败: {e}")
    if len(key) != 32:
        raise RuntimeError(f"解密 key 长度异常: {len(key)}（应为 32）")
    if len(raw) < 28:
        raise RuntimeError(f"密文长度异常: {len(raw)}")
    iv, ct, tag = raw[:12], raw[12:-16], raw[-16:]
    cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
    try:
        return cipher.decrypt_and_verify(ct, tag).decode("utf-8")
    except Exception as e:
        # tag 校验失败 = key 对不上，不能吞
        raise RuntimeError(f"AppSecret 解密失败（密钥不匹配）: {e}")


async def poll_bind_result(task_id: str) -> Dict[str, Any]:
    """轮询绑定结果。完成时解密并落库。"""
    raw = SettingsModel.get(K_TASK, "") or ""
    try:
        task_data = json.loads(raw) if raw else {}
    except Exception:
        task_data = {}
    if not task_id:
        task_id = task_data.get("task_id") or ""
    if not task_id:
        return {"status": "expired", "message": "没有待处理的绑定任务"}

    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(QQ_BIND_POLL_URL, json={"task_id": task_id})
        resp.raise_for_status()
        data = resp.json()
    if data.get("retcode") != 0:
        return {"status": "error", "message": str(data.get("msg") or data)}
    d = data.get("data") or {}
    # BindStatus 枚举：NONE=0 PENDING=1 COMPLETED=2 EXPIRED=3
    status = int(d.get("status") or 0)
    if status == 0:
        return {"status": "waiting", "message": "任务已创建，等待扫码"}
    if status == 1:
        # PENDING：还没完成绑定（未扫码，或已扫码但还没在手机上确认）
        return {"status": "waiting", "message": "等待扫码，扫码后请在手机 QQ 上确认"}
    if status == 3:
        return {"status": "expired", "message": "二维码已过期，请重新获取"}
    # status == 2 → 完成
    appid = (d.get("bot_appid") or "").strip()
    enc = (d.get("bot_encrypt_secret") or "").strip()
    owner = (d.get("user_openid") or "").strip()
    if not appid or not enc:
        return {"status": "error", "message": "绑定结果缺少 AppID 或密文"}
    key_b64 = task_data.get("key") or ""
    secret = _decrypt_secret(enc, key_b64)
    SettingsModel.set(K_APPID, appid)
    SettingsModel.set(K_SECRET, secret)
    if owner:
        SettingsModel.set(K_OWNER, owner)
    SettingsModel.set(K_TASK, "")
    _save_status(bot_appid=appid, owner_openid=owner, connected=False, last_error="")
    # 绑定成功后立刻起网关
    try:
        await start()
    except Exception as e:
        logger.warning("绑定后启动网关失败: %s", e)
    return {"status": "done", "message": "绑定成功", "bot_appid": appid,
            "owner_openid": owner}


def unbind() -> Dict[str, Any]:
    """解绑：清凭据 + 停网关。"""
    for k in (K_APPID, K_SECRET, K_OWNER, K_TASK):
        SettingsModel.set(k, "")
    _save_status(connected=False, bot_appid="", owner_openid="", last_error="")
    try:
        stop()
    except Exception:
        pass
    return {"message": "已解绑"}


# ---------------------------------------------------------------------------
# access_token
# ---------------------------------------------------------------------------

_token_cache: Dict[str, Any] = {"token": "", "expire_at": 0.0}


async def get_access_token(force: bool = False) -> str:
    """取 access_token（内存缓存，提前 5 分钟刷新）。"""
    now = time.time()
    if not force and _token_cache["token"] and _token_cache["expire_at"] - now > 300:
        return _token_cache["token"]
    appid = SettingsModel.get(K_APPID, "") or ""
    secret = SettingsModel.get(K_SECRET, "") or ""
    if not appid or not secret:
        raise RuntimeError("QQ 机器人未绑定")
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(QQ_TOKEN_URL, json={"appId": appid, "clientSecret": secret})
        resp.raise_for_status()
        data = resp.json()
    token = data.get("access_token") or ""
    if not token:
        raise RuntimeError(f"获取 access_token 失败: {data.get('message') or data}")
    expires = int(data.get("expires_in") or 7200)
    _token_cache["token"] = token
    _token_cache["expire_at"] = now + expires
    return token


# ---------------------------------------------------------------------------
# 发消息
# ---------------------------------------------------------------------------

# msg_id → {"count": 已回复次数, "seq": 该消息的 msg_seq 计数, "ts": 最近一次回复时间}
_reply_state: Dict[str, Dict[str, Any]] = {}
_proactive_seq = 0


def _reply_quota_ok(msg_id: str, is_group: bool) -> bool:
    """检查某条用户消息的被动回复次数是否还有额度（有效期 60 分钟）。"""
    now = time.time()
    st = _reply_state.get(msg_id)
    if not st or now - st.get("ts", 0) > REPLY_WINDOW:
        _reply_state[msg_id] = {"count": 0, "seq": 0, "ts": now}
        st = _reply_state[msg_id]
    limit = REPLY_MAX_GROUP if is_group else REPLY_MAX_C2C
    if st["count"] >= limit:
        return False
    st["count"] += 1
    st["ts"] = now
    # 清理过期条目
    if len(_reply_state) > 500:
        for k in [k for k, v in _reply_state.items() if now - v.get("ts", 0) > REPLY_WINDOW]:
            _reply_state.pop(k, None)
    return True


def _next_msg_seq(msg_id: Optional[str]) -> int:
    """同一 msg_id 的 msg_seq 必须递增，否则重复发送会失败。"""
    global _proactive_seq
    if not msg_id:
        _proactive_seq += 1
        return _proactive_seq
    st = _reply_state.setdefault(msg_id, {"count": 0, "seq": 0, "ts": time.time()})
    st["seq"] += 1
    return st["seq"]


async def send_c2c(openid: str, content: str, markdown: bool = False,
                   msg_id: Optional[str] = None) -> Dict[str, Any]:
    """发私聊消息。传 msg_id 即为被动回复（回复用户消息）。"""
    token = await get_access_token()
    body: Dict[str, Any] = {"msg_seq": _next_msg_seq(msg_id), "msg_type": 2 if markdown else 0}
    if msg_id:
        body["msg_id"] = msg_id
    if markdown:
        body["markdown"] = {"content": content}
    else:
        body["content"] = content
    url = f"{QQ_API_BASE}/v2/users/{openid}/messages"
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(url, json=body, headers={
            "Authorization": f"QQBot {token}",
            "Content-Type": "application/json",
        })
    if resp.status_code >= 400:
        raise RuntimeError(f"发消息失败 {resp.status_code}: {resp.text[:300]}")
    return resp.json()


async def send_group(group_openid: str, content: str, markdown: bool = False,
                     msg_id: Optional[str] = None) -> Dict[str, Any]:
    """发群消息。传 msg_id 即为被动回复。"""
    token = await get_access_token()
    body: Dict[str, Any] = {"msg_seq": _next_msg_seq(msg_id), "msg_type": 2 if markdown else 0}
    if msg_id:
        body["msg_id"] = msg_id
    if markdown:
        body["markdown"] = {"content": content}
    else:
        body["content"] = content
    url = f"{QQ_API_BASE}/v2/groups/{group_openid}/messages"
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(url, json=body, headers={
            "Authorization": f"QQBot {token}",
            "Content-Type": "application/json",
        })
    if resp.status_code >= 400:
        raise RuntimeError(f"发群消息失败 {resp.status_code}: {resp.text[:300]}")
    return resp.json()


async def test_send() -> Dict[str, Any]:
    """发一条测试消息给主人。"""
    owner = SettingsModel.get(K_OWNER, "") or ""
    if not owner:
        raise RuntimeError("没有记录主人 openid（扫码绑定时未返回）")
    await send_c2c(owner, "【115 分享中心】机器人连接测试成功 ✅")
    return {"message": "测试消息已发送"}


# ---------------------------------------------------------------------------
# 网关（WebSocket 反向连接）
# ---------------------------------------------------------------------------

_gateway_task: Optional[asyncio.Task] = None
_stop_flag = False
_seen_msg_idx: List[str] = []   # 去重（最近 500 条）


def _mark_seen(key: str) -> bool:
    """幂等键。返回 True 表示是重复消息（应丢弃）。"""
    if not key:
        return False
    if key in _seen_msg_idx:
        return True
    logger.info("QQ 收到新消息 key=%s", key)
    _seen_msg_idx.append(key)
    if len(_seen_msg_idx) > 500:
        del _seen_msg_idx[:100]
    return False


def _scene_msg_idx(d: Dict[str, Any], msg_id: str) -> str:
    """取幂等键。message_scene.ext 在不同场景下可能是 dict 也可能是 list。"""
    scene = d.get("message_scene") or {}
    idx = ""
    if isinstance(scene, dict):
        ext = scene.get("ext")
        if isinstance(ext, dict):
            idx = ext.get("msg_idx") or ""
        elif isinstance(ext, list):
            for item in ext:
                if isinstance(item, dict) and item.get("msg_idx"):
                    idx = item["msg_idx"]
                    break
    return str(idx or msg_id)


def _extract_at_prefix(text: str) -> str:
    """剥掉群消息里的 @机器人 前缀。"""
    t = (text or "").strip()
    # 官方群里 @机器人 会带上 mention 段；这里兜底剥掉开头的 @xxx
    t = re.sub(r"^\s*@[\w一-鿿\-\s]{1,20}\s+", "", t)
    return t.strip()


async def _handle_dispatch(payload: Dict[str, Any]):
    """处理一条 Gateway Dispatch 事件（payload 是完整帧，含 t / d / s）。"""
    t = payload.get("t") or ""
    d = payload.get("d") or {}
    # 被动回复必须带 msg_id（事件里的 d.id）
    msg_id = d.get("id") or ""
    if t == "C2C_MESSAGE_CREATE":
        author = d.get("author") or {}
        user_openid = author.get("user_openid") or d.get("user_openid") or ""
        content = (d.get("content") or "").strip()
        logger.info("QQ 私聊消息 msg_id=%s user=%s content=%r",
                    msg_id, (user_openid or "")[:12], content[:80])
        if _mark_seen(_scene_msg_idx(d, msg_id)):
            logger.info("QQ 消息 %s 被去重丢弃", msg_id)
            return
        await _process_command(user_openid, content, group_openid=None, msg_id=msg_id)
    elif t == "GROUP_AT_MESSAGE_CREATE":
        author = d.get("author") or {}
        user_openid = author.get("user_openid") or ""
        group_openid = d.get("group_openid") or ""
        content = _extract_at_prefix(d.get("content") or "")
        logger.info("QQ 群消息 msg_id=%s user=%s group=%s content=%r",
                    msg_id, (user_openid or "")[:12], (group_openid or "")[:12],
                    content[:80])
        if _mark_seen(_scene_msg_idx(d, msg_id)):
            logger.info("QQ 群消息 %s 被去重丢弃", msg_id)
            return
        await _process_command(user_openid, content, group_openid=group_openid, msg_id=msg_id)
    else:
        logger.debug("QQ 未处理的 Dispatch 事件: t=%s", t)


async def _process_command(user_openid: str, content: str, group_openid: Optional[str],
                           msg_id: str = ""):
    """把一条 QQ 消息交给 AI 助手处理。"""
    owner = SettingsModel.get(K_OWNER, "") or ""
    is_group = bool(group_openid)
    if not owner:
        reply = "机器人还没绑定主人权限，请在网页端完成扫码绑定。"
        await _reply(group_openid, user_openid, reply, msg_id=msg_id)
        return
    if user_openid != owner:
        reply = "无权限：只有绑定者本人可以下指令。"
        await _reply(group_openid, user_openid, reply, msg_id=msg_id)
        return
    if not content:
        return
    # 被动回复次数上限：单聊 4 次 / 群聊 5 次（对同一条用户消息）
    # 超过上限后平台也会拒绝再发，所以只记日志不再回复
    if msg_id and not _reply_quota_ok(msg_id, is_group):
        limit = REPLY_MAX_GROUP if is_group else REPLY_MAX_C2C
        logger.info("QQ 消息 %s 回复次数已达上限（%d 次）", msg_id, limit)
        return
    _save_status(last_message_at=time.strftime("%Y-%m-%d %H:%M:%S"))
    try:
        import ai_chat_service
        model = (SettingsModel.get("ai_chat_model", "") or "").strip() or None
        # 绑定者本人的 QQ 消息并入 Web 默认会话，网页与 QQ 共用同一份对话历史
        sid = "web:default" if user_openid == owner else f"qq:{user_openid}"
        t0 = time.time()
        logger.info("QQ 指令开始处理 sid=%s model=%s text=%r", sid, model, content[:80])
        result = await ai_chat_service.handle_message(sid, content, model=model)
        reply = result.get("reply") or "（无回复）"
        logger.info("QQ 指令处理完成 intent=%r 耗时 %.1fs 回复 %d 字",
                    result.get("intent"), time.time() - t0, len(reply))
    except Exception as e:
        logger.exception("QQ 指令处理失败")
        reply = f"指令处理失败：{e}"
    await _reply(group_openid, user_openid, reply, msg_id=msg_id)


async def _reply(group_openid: Optional[str], user_openid: str, text: str, msg_id: str = ""):
    """把回复发出去（群→群接口，私聊→私聊接口）。"""
    target = f"群 {group_openid[:12]}" if group_openid else f"私聊 {user_openid[:12]}"
    try:
        if group_openid:
            await send_group(group_openid, text, msg_id=msg_id or None)
        else:
            await send_c2c(user_openid, text, msg_id=msg_id or None)
        logger.info("QQ 回复已发送 → %s（%d 字，msg_id=%s）", target, len(text), msg_id)
    except Exception as e:
        logger.warning("QQ 回复发送失败 → %s（msg_id=%s）: %s", target, msg_id, e)


async def _gateway_loop(token: str, ws_url: str):
    """一条网关连接的生命周期。"""
    from websockets.asyncio.client import connect
    async with connect(ws_url, open_timeout=20, ping_interval=None) as ws:
        await ws.send(json.dumps({
            "op": 2,
            "d": {
                "token": f"QQBot {token}",
                "intents": INTENT_GROUP_AND_C2C | INTENT_BUTTON,
                "shard": [0, 1],
                "properties": {},
            },
        }))
        _save_status(connected=True, last_error="")
        logger.info("QQ 网关已连接（Identify 已发送）: %s", ws_url)
        last_seq = [None]
        hb_task: Optional[asyncio.Task] = None

        async def heartbeat(interval_s: float):
            # 服务端每 interval 秒会发 op=1 索要心跳，但客户端也需按周期主动上报，
            # 否则会出现 4009 Session timed out（实测 60~120 秒准时掉线）。
            try:
                while True:
                    await asyncio.sleep(interval_s)
                    await ws.send(json.dumps({"op": 1, "d": last_seq[0]}))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("QQ 心跳发送中断: %s", e)
                return

        try:
            while True:
                raw = await ws.recv()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                op = msg.get("op")
                if op == 0:
                    last_seq[0] = msg.get("s", last_seq[0])
                    try:
                        await _handle_dispatch(msg)
                    except Exception:
                        logger.exception("QQ 事件处理失败: %s", msg.get("t"))
                elif op == 10:
                    interval = (msg.get("d") or {}).get("heartbeat_interval") or 30000
                    secs = max(1.0, float(interval) / 1000.0)
                    await ws.send(json.dumps({"op": 1, "d": None}))
                    if hb_task:
                        hb_task.cancel()
                    hb_task = asyncio.create_task(heartbeat(secs))
                elif op == 1:
                    await ws.send(json.dumps({"op": 1, "d": last_seq[0]}))
                elif op == 11:
                    pass
                elif op == 7:
                    # 服务端要求重连
                    logger.warning("QQ 网关要求重连（op=7），断开当前连接")
                    break
                elif op == 9:
                    # invalid session → 重新 Identify
                    logger.warning("QQ 网关会话失效（op=9），重新 Identify")
                    await ws.send(json.dumps({
                        "op": 2,
                        "d": {"token": f"QQBot {token}",
                              "intents": INTENT_GROUP_AND_C2C | INTENT_BUTTON,
                              "shard": [0, 1], "properties": {}},
                    }))
        finally:
            if hb_task:
                hb_task.cancel()


async def _run_gateway():
    """网关主循环：取 token → 连网关 → 断线退避重连。"""
    global _stop_flag
    delay_idx = 0
    while not _stop_flag:
        try:
            token = await get_access_token()
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(QQ_GATEWAY_URL, headers={
                    "Authorization": f"QQBot {token}"})
                resp.raise_for_status()
                gw = resp.json()
            ws_url = gw.get("url") or gw.get("sandbox")
            if not ws_url:
                raise RuntimeError(f"网关未返回 url: {gw}")
            await _gateway_loop(token, ws_url)
            delay_idx = 0
            logger.info("QQ 网关连接正常结束，准备重连")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("QQ 网关异常: %s", e)
            _save_status(connected=False, last_error=str(e)[:200])
        if _stop_flag:
            break
        wait = _RECONNECT_DELAYS[min(delay_idx, len(_RECONNECT_DELAYS) - 1)]
        delay_idx += 1
        logger.info("QQ 网关 %d 秒后重连（第 %d 次）", wait, delay_idx)
        await asyncio.sleep(wait)
    _save_status(connected=False)
    logger.info("QQ 网关已停止")


async def start():
    """启动网关（幂等）。"""
    global _gateway_task, _stop_flag
    if not is_bound():
        return False
    if _gateway_task and not _gateway_task.done():
        return True
    _stop_flag = False
    _gateway_task = asyncio.create_task(_run_gateway())
    return True


def stop():
    """停止网关。"""
    global _stop_flag, _gateway_task
    _stop_flag = True
    if _gateway_task and not _gateway_task.done():
        _gateway_task.cancel()
    _gateway_task = None
    _save_status(connected=False)
