import os

BOT_SERVER = os.getenv(
    "BOT_SERVER", "127.0.0.1"
)  # IP at which Bot server is running and listening for the events
BOT_PORT = int(
    os.getenv("BOT_PORT", 8080)
)  # port at which bot server is running and listening for events
STT_MODEL = os.getenv("STT_MODEL", "gpt-realtime")  # openai stt model
TTS_MODEL = os.getenv("TTS_MODEL", "gpt-4o-mini-tts")  # openai tts model
TTS_VOICE = os.getenv("TTS_VOICE", "nova")  # openai tts voice
REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(os.getenv("REDIS_PORT", 6379))
TTS_ENGINE = os.getenv(
    "TTS_ENGINE", "sarvam"
)  # selecting tts engine 'sarvam','deepgram','openai'
STT_ENGINE = os.getenv(
    "STT_ENGINE", "sarvam"
)  # selecting tts engine 'sarvam','openai'
LLM_ENGINE = os.getenv(
    "LLM_ENGINE", "sarvam"
)  # selecting tts engine 'sarvam','openai'
SARVAM_API_KEY = os.getenv("SARVAM_API_KEY","")
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY","")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY","")
