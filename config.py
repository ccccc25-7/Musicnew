from os import getenv
from dotenv import load_dotenv

load_dotenv()

class Config:
    def __init__(self):
        self.API_ID = int(getenv("API_ID", 0))
        self.API_HASH = getenv("API_HASH")

        self.BOT_TOKEN = getenv("BOT_TOKEN")
        self.MONGO_URL = getenv("MONGO_URL")

        self.LOGGER_ID = int(getenv("LOGGER_ID", 0))
        self.OWNER_ID = int(getenv("OWNER_ID", 0))

        self.DURATION_LIMIT = int(getenv("DURATION_LIMIT", 60)) * 60
        self.QUEUE_LIMIT = int(getenv("QUEUE_LIMIT", 20))
        self.PLAYLIST_LIMIT = int(getenv("PLAYLIST_LIMIT", 20))

        # Hard cap (seconds) beyond which download/stream is rejected outright.
        self.DL_HARD_LIMIT = int(getenv("DL_HARD_LIMIT", 1800))

        # Primary streaming API + fallback download API.
        self.QUOTE_API = getenv("QUOTE_API", "https://quote.yuri.ly/generate.png")
        self.YT_DATA_API_KEY = "AIzaSyCuc6S__INZLIb5iVIk9lzZKbdz4OX8Hsk"
        self.YTAPI_URL = getenv("YTAPI_URL", "http://165.232.182.138:8000").rstrip("/")
        self.FALLBACK_URL = getenv("FALLBACK_URL", "https://api01.shrutibots.site").rstrip("/")
        self.FALLBACK_APIKEY = getenv("FALLBACK_APIKEY", "ShrutiBotshvqr8bzWtz4WJCgjNSkp")
        # Telegram channel used as file_id storage for the fallback pipeline.
        self.STORAGE_CHANNEL = int(getenv("STORAGE_CHANNEL", 0))

        self.SESSION1 = getenv("SESSION", None)
        self.SESSION2 = getenv("SESSION2", None)
        self.SESSION3 = getenv("SESSION3", None)

        self.SUPPORT_CHANNEL = getenv("SUPPORT_CHANNEL", "https://t.me/olegio")
        self.SUPPORT_CHAT = getenv("SUPPORT_CHAT", "https://t.me/olegio")
        self.DEV_USER = getenv("DEV_USER", "")

        self.AUTO_LEAVE: bool = getenv("AUTO_LEAVE", "False").lower() == "true"
        self.AUTO_END: bool = getenv("AUTO_END", "False").lower() == "true"
    
        self.THUMB_GEN: bool = getenv("THUMB_GEN", "True").lower() == "true"
        self.VIDEO_PLAY: bool = getenv("VIDEO_PLAY", "True").lower() == "true"

        self.LANG_CODE = getenv("LANG_CODE", "en")

        self.COOKIES_URL = [
            url for url in getenv("COOKIES_URL", "").split(" ")
            if url and "batbin.me" in url
        ]
        self.DEFAULT_THUMB = getenv("DEFAULT_THUMB", "https://files.catbox.moe/onc6xg.jpg")
        self.PING_IMG = getenv("PING_IMG", "https://files.catbox.moe/onc6xg.jpg")
        self.START_IMG = getenv("START_IMG", "https://files.catbox.moe/onc6xg.jpg")

    def check(self):
        
        missing = [
            var
            for var in ["API_ID", "API_HASH", "BOT_TOKEN", "MONGO_URL", "LOGGER_ID", "OWNER_ID", "SESSION1"]
            if not getattr(self, var)
        ]
        if missing:
            raise SystemExit(f"Missing required environment variables: {', '.join(missing)}")
