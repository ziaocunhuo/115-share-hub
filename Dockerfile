FROM python:3.12-slim

# 时区必须显式安装：代码里用 SQLite 的 datetime('now','localtime')，
# 容器默认 UTC 会让播放历史等时间戳差 8 小时。
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8080

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 依赖层单独缓存：只改代码时不会重装依赖
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY backend /app/backend
COPY frontend /app/frontend

# 运行期数据（SQLite / Cookie / STRM / uploads / 日志）由 volume 持久化
RUN mkdir -p /app/backend/data
VOLUME ["/app/backend/data"]

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/drama/list', timeout=3).status==200 else 1)"

CMD ["python", "backend/main.py"]
