# 115 Share Hub

115 网盘分享链接管理工具：批量转存 → 自动分享 → 违规清理 → 媒体库整理 → STRM 播放，
并附带追剧日历、播放历史、AI 助手与 QQ 机器人。

技术栈：Python 3.11 / FastAPI / httpx / SQLite / Vue 3 / Element Plus（本地 vendor 引入，无需构建）。

> 本工具只操作**你自己账号**下的 115 文件与分享，所有凭据只存在本机 SQLite 与 data 目录，不联网上报。

---

## 功能一览

| 模块 | 说明 |
|---|---|
| 批量转存 | 上传 txt 提取 115 链接，按防风控间隔逐条转存，双指纹去重（md5 + 115 SHA1） |
| 自动分享 | 转存后自动建分享，强制永久 + 随机提取码 + 链接自动填口令 |
| 审核监控 | 轮询分享审核状态，违规（`have_vio_file=1`）自动取消并可开关总闸 |
| 媒体库整理 | 递归扫描源目录 → 标题清洗 → TMDB 识别刮削 → Emby 规范命名 → 生成分享 + STRM |
| 媒体库播放 | 按作品聚合封面，分集列表，302 直链播放（VLC / Infuse / Emby / dandanplay） |
| 播放历史 | 按作品合并成一张封面，记录到秒，断点续播，可删除/清空 |
| 追剧日历 | 按 TMDB 更新日期巡检，新集入库时写网页会话 + QQ 私聊推送通知 |
| 盘搜补集 | 对接自建 [pansou](https://github.com/fish2018/pansou) 实例，缺集自动补、新作品入库，零转存 |
| STRM 巡检 | 只针对「不转存入库」的 STRM 做失效检测与补传 |
| AI 助手 | 自然语言下达指令，意图白名单 + 计划确认两段式，写操作必须确认 |
| QQ 机器人 | QQ 开放平台官方机器人 WS 反向连接，与网页共用同一 AI 会话 |
| WebDAV | 客户端连外部 WebDAV（NAS / OpenList / Alist），服务端把 STRM / 媒体库暴露出去 |
| 临时文件清理 | 定期清理本地 uploads / 孤儿 STRM / 日志与 115 网盘暂存区，可预演 |

前端为单页应用，底部导航五视图：**媒体库 / 添加链接 / 追剧 / 历史 / AI 助手**。
移动端（<768px）自动切换卡片式布局。

---

## 快速开始

```bash
# 1. 安装依赖（建议虚拟环境）
python -m venv backend/.venv
backend/.venv/Scripts/pip install -r backend/requirements.txt   # Windows
# source backend/.venv/bin/activate && pip install -r backend/requirements.txt  # Linux/macOS

# 2. 启动
python backend/main.py            # 默认 0.0.0.0:8080，可用 APP_PORT 覆盖
```

打开 `http://127.0.0.1:8080`，用 115 App 扫码登录（或填 Cookie）。
首次启动自动建库 `backend/data/115_share_hub.db` 并做幂等迁移。

### 环境变量（`backend/config.py`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `APP_HOST` | `0.0.0.0` | 监听地址 |
| `APP_PORT` | `8080` | 监听端口 |
| `APP_DEBUG` | `false` | 开启 uvicorn reload |
| `AUDIT_CHECK_INTERVAL` | `30` | 审核状态轮询间隔（秒） |
| `CLEANUP_AFTER_SHARE` | `false` | 分享后删源。**默认不删**：删源后 pickcode 失效，115 按指纹永久记「已接收」，重存撞 errno 4200045 导致永远播不了 |
| `SHARE_PASSWORD` | 空 | 提取码；留空则每条分享随机 4 位 |
| `MAX_CONCURRENT_TASKS` | `5` | 最大并发任务数 |

其余配置（AI 接口、TMDB Key、QQ 机器人与盘搜地址、播放来源、各监控开关）都在**界面侧栏**里改，存 SQLite `settings` 表，无需重启。

---

## Docker 部署

仓库自带 `Dockerfile` 与 `docker-compose.yml`，基础镜像 `python:3.12-slim`。

### 方式一：docker compose（推荐）

```bash
# 1. 准备持久化目录（SQLite / Cookie / STRM / uploads / 日志都写在这里）
mkdir -p backend/data

# 2. 构建并后台启动
docker compose up -d --build

# 3. 看状态与日志
docker compose ps
docker compose logs -f --tail=100
```

访问 `http://<宿主机IP>:8080`，扫码登录即可。
`restart: unless-stopped` 保证崩溃或重启宿主机后自动拉起。

### 方式二：docker run

```bash
docker build -t 115-share-hub:latest .

docker run -d --name 115-share-hub \
  --restart unless-stopped \
  -p 8080:8080 \
  -e TZ=Asia/Shanghai \
  -e CLEANUP_AFTER_SHARE=false \
  -v "$(pwd)/backend/data:/app/backend/data" \
  115-share-hub:latest
```

### 升级 / 备份 / 常见问题

```bash
# 升级：拉新代码后重建镜像（data 卷不动，数据不丢）
git pull && docker compose up -d --build

# 备份：只需拷 data 目录（含 SQLite 与 Cookie）
tar czf 115-backup-$(date +%F).tar.gz backend/data

# 查看健康状态（镜像内置 HEALTHCHECK，探活 /api/drama/list）
docker inspect --format '{{.State.Health.Status}}' 115-share-hub
```

| 问题 | 原因与处理 |
|---|---|
| 播放历史时间差 8 小时 | 镜像已装 `tzdata` 并设 `TZ=Asia/Shanghai`；若自建镜像未装，`datetime('now','localtime')` 会退回 UTC |
| 启动报数据库只读 / Permission denied | 宿主 `backend/data` 属主不是容器用户。`sudo chown -R 1000:1000 backend/data`，或去掉 compose 里注释掉的 `user:` 行 |
| 扫码登录后重启又掉登录 | `backend/data` 没挂 volume，容器重建即丢 `115_cookies.txt` |
| 盘搜连不上 | 容器内的 `localhost:8888` 是容器自己。把盘搜地址改成 `http://<宿主机局域网IP>:8888` 或 `http://host.docker.internal:8888` |
| 外网访问播放地址不对 | 侧栏「外部访问地址」填公网域名，STRM 里的播放链接才会用该地址 |
| 需要 IPv6 / 端口冲突 | 改 compose 的 `ports` 左侧，如 `"18080:8080"` |

> 容器内**不要**改代码，改动会在重建时丢失。所有可调项都在界面侧栏（存 SQLite），需要改代码请改宿主机源码后重建镜像。

---

## 目录结构

```
115-share-hub/
├── Dockerfile                      # python:3.12-slim + tzdata，内置 healthcheck
├── docker-compose.yml              # 一键部署，只挂 backend/data
├── .dockerignore
├── backend/
│   ├── main.py                     # FastAPI 入口：全部路由 + 后台任务调度
│   ├── config.py                   # 基础配置（环境变量）
│   ├── database.py                 # SQLite 模型与幂等迁移
│   ├── p115_client.py              # 115 API 客户端（扫码/Cookie/转存/分享/上传）
│   ├── m115_crypto.py              # 115 新版取直链的 ECDH + AES 加解密
│   ├── task_service.py             # 转存 → 分享 → 审核 → STRM 主链路
│   ├── cleanup_service.py          # 违规分享扫描与取消
│   ├── library_service.py          # 媒体库整理（扫描 → 识别 → 命名 → 分享 → STRM）
│   ├── category_rules.py           # 六分类判定规则
│   ├── tmdb_service.py             # TMDB 识别与刮削（缓存 + 节流 + 熔断）
│   ├── ai_service.py               # AI 识别 / 改名
│   ├── ai_chat_service.py          # AI 助手对话（意图白名单 + 计划确认）
│   ├── qq_service.py               # QQ 官方机器人 WS 反向连接
│   ├── pansou_service.py           # 盘搜监控 / 补集 / 入库
│   ├── drama_service.py            # 追剧日历与新集通知
│   ├── play_service.py             # 302 播放服务（直链解析 + LRU 缓存）
│   ├── play_history_service.py     # 播放历史与断点续播
│   ├── strm_probe_service.py       # STRM 失效巡检
│   ├── storage_cleanup_service.py  # 本地 / 网盘临时文件清理
│   ├── webdav_client.py            # WebDAV 客户端
│   ├── webdav_server.py            # WebDAV 服务端
│   ├── requirements.txt
│   └── data/                       # 运行期数据（不入库）：SQLite / Cookie / STRM / uploads
└── frontend/
    ├── templates/index.html        # 单页应用
    └── static/
        ├── css/style.css           # 全部样式（含移动端媒体查询）
        ├── js/app.js               # 全部前端逻辑
        └── vendor/                 # Vue 3 / Element Plus 本地副本
```

完整的架构、数据库 schema、115 API 实测要点与历史 bug 备忘见 [开发文档.md](开发文档.md)。

---

## 主要 API

完整路由清单见 [开发文档.md](开发文档.md#五rest-api-一览)。常用：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/api/ai/config` | AI 接口与对话模型配置 |
| POST | `/api/ai/chat` · `/api/ai/chat/confirm` | AI 助手对话与计划确认 |
| GET/POST | `/api/drama/list` · `/api/drama/add` | 追剧列表 / 添加 |
| GET/POST | `/api/drama/notify` | 新集入库通知开关 |
| GET/POST | `/api/play/history` | 播放历史（按作品分组）/ 上报进度 |
| GET/POST | `/api/play/source` | 播放来源三档开关 |
| GET/POST | `/api/pansou/config` · `/api/pansou/scan` | 盘搜配置 / 立即扫描 |
| GET/POST | `/api/tmdb/config` | TMDB Key 与代理 |
| GET/POST | `/api/qq/status` · `/api/qq/qrcode` | QQ 机器人状态 / 绑定 |
| GET | `/play/{link_id}/{file_name}` | 302 跳转播放 |
| GET | `/api/media/list` · `/api/media/work` | 媒体库列表 / 按作品取全部集 |

---

## 设计要点

- **不删源**：115 按文件指纹永久记录「已接收」，删源后重存必撞 errno 4200045。保留源 = pickcode 持续有效 = 播放永远可用。
- **播放走 share/downurl 直取**：对自己的永久分享直接取直链，不转存，绕过 4200045；直链带 LRU 缓存 + single-flight 合并，降低风控。
- **盘搜零转存**：补缺集时只生成 STRM 指向原分享，不占自己网盘空间。
- **AI 写操作两段式**：模型只产出计划，必须用户确认后才执行，避免猜参数乱跑。
- **全站单色**：CSS 只有 `--primary: #06b6d4` 一种彩色。

---

## 已知限制

- 仅支持 115 网盘，且需自己账号的 Cookie / 扫码登录。
- SQLite 单机存储，不做跨设备同步。
- TMDB 需自备 API Key（可填代理）。
- 盘搜需自建 [pansou](https://github.com/fish2018/pansou) 实例，默认地址 `http://localhost:8888`。
- QQ 机器人需在 QQ 开放平台自行创建应用并绑定。

## 免责声明

本项目仅供个人学习与自用，请遵守 115 网盘与相关服务的使用条款。因使用本工具导致的账号风控、内容审核或数据损失，作者不承担责任。
