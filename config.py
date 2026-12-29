import os
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
# Telegram Bot API upload limit is 50 MB for standard bots
MAX_FILE_SIZE_MB: int = int(os.getenv("MAX_FILE_SIZE_MB", "49"))
MAX_FILE_SIZE_BYTES: int = MAX_FILE_SIZE_MB * 1024 * 1024
REQUEST_TIMEOUT: int = int(os.getenv("REQUEST_TIMEOUT", "60"))
DOWNLOAD_DIR: str = os.getenv("DOWNLOAD_DIR", "downloads")
