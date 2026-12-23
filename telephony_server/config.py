import os

ARI_USER = os.getenv("ARI_USER", "asterisk")  # ARI username
ARI_PASS = os.getenv("ARI_PASS", "asterisk")  # ARI password
APP = os.getenv(
    "APP", "voicebot-app"
)  # ARI Application name similar to Stasis dialplan application name
BOT_URL = os.getenv(
    "BOT_URL", "ws://127.0.0.1:8080"
)  # Bot url to connect and send streaming events on it
RTP_SERVER = os.getenv(
    "RTP_SERVER", "0.0.0.0"
)  # Listening media stream on this server
RTP_PORT = int(os.getenv("RTP_PORT", 6000))  # Port of media server
ASTERISK_SERVER = os.getenv(
    "ASTERISK_SERVER", "localhost"
)  # ARI app listening on this
ASTERISK_PORT = os.getenv("ASTERISK_PORT", "8088")
ASTERISK_SERVER_IP = os.getenv(
    "ASTERISK_SERVER_IP", "127.0.0.1"
)  # This is the IP published in events to Bot so Bot can post tts to this ip
EXTERNAL_APP_SERVER = os.getenv(
    "EXTERNAL_APP_SERVER", "127.0.0.1"
)  # Here at this IP external media channel is created
CODEC = os.getenv("CODEC", "ulaw")  # codec for streaming
REDIS_HOST = os.getenv("REDIS_HOST", "localhost")  # Redis server
REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))  # Redis port