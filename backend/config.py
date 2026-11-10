"""
115网盘分享链接管理工具 - 配置文件
"""
import os
from pathlib import Path

# 基础路径
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STRM_DIR = DATA_DIR / "strm"
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "115_share_hub.db"

# 确保目录存在
DATA_DIR.mkdir(exist_ok=True)
STRM_DIR.mkdir(exist_ok=True)
UPLOAD_DIR.mkdir(exist_ok=True)

# 应用配置
APP_HOST = os.getenv("APP_HOST", "0.0.0.0")
APP_PORT = int(os.getenv("APP_PORT", "8080"))
APP_DEBUG = os.getenv("APP_DEBUG", "false").lower() == "true"

# Cookie存储路径
COOKIE_FILE = DATA_DIR / "115_cookies.txt"

# 任务配置
MAX_CONCURRENT_TASKS = int(os.getenv("MAX_CONCURRENT_TASKS", "5"))
AUDIT_CHECK_INTERVAL = int(os.getenv("AUDIT_CHECK_INTERVAL", "30"))  # 秒
CLEANUP_AFTER_SHARE = os.getenv("CLEANUP_AFTER_SHARE", "true").lower() == "true"

# 分享配置
# 分享访问密码（提取码）：留空则每个分享随机生成4位
SHARE_PASSWORD = os.getenv("SHARE_PASSWORD", "")

# 115 API配置
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
