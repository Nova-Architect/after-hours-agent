"""Configuration loaded from environment variables."""
import os
from datetime import datetime, time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


# --- Messaging channel ---
# "mock" runs everything locally with no provider account at all.
# "sms" and "whatsapp" go through Twilio.
MESSAGING_CHANNEL = os.getenv("MESSAGING_CHANNEL", "mock")
if MESSAGING_CHANNEL not in {"mock", "sms", "whatsapp"}:
    raise RuntimeError("MESSAGING_CHANNEL must be mock, sms, or whatsapp")

# --- Twilio ---
# Only required when actually talking to Twilio. In mock mode these can be
# blank, so the project runs on a machine with no Twilio account.
_needs_twilio = MESSAGING_CHANNEL != "mock"
_get = _require if _needs_twilio else (lambda n: os.getenv(n, ""))

TWILIO_ACCOUNT_SID = _get("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = _get("TWILIO_AUTH_TOKEN")
TWILIO_PHONE_NUMBER = _get("TWILIO_PHONE_NUMBER")

# The public HTTPS base URL Twilio uses to reach you.
# Local dev: your ngrok URL. Production: your Railway URL.
# This MUST be set explicitly -- see verify_twilio in main.py for why request.url is unreliable.
PUBLIC_BASE_URL = _require("PUBLIC_BASE_URL").rstrip("/")

# --- Database ---
DATABASE_URL = _require("DATABASE_URL")

# --- Business configuration ---
BUSINESS_NAME = os.getenv("BUSINESS_NAME", "Our office")
BUSINESS_TIMEZONE = ZoneInfo(os.getenv("BUSINESS_TIMEZONE", "America/Phoenix"))
BUSINESS_OPEN = time.fromisoformat(os.getenv("BUSINESS_OPEN", "09:00"))
BUSINESS_CLOSE = time.fromisoformat(os.getenv("BUSINESS_CLOSE", "17:00"))
# Monday=0 ... Sunday=6
BUSINESS_DAYS = {int(d) for d in os.getenv("BUSINESS_DAYS", "0,1,2,3,4").split(",")}

# --- Agent / LLM ---
# Groq's free tier, via the OpenAI-compatible endpoint. Swap LLM_BASE_URL and
# LLM_MODEL to move to OpenAI, Gemini, or anything else that speaks the same
# protocol -- no code change required.
LLM_API_KEY = os.getenv("GROQ_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "llama-3.3-70b-versatile")

MAX_NAME_ASKS = int(os.getenv("MAX_NAME_ASKS", "2"))
MAX_TIME_ASKS = int(os.getenv("MAX_TIME_ASKS", "2"))
MAX_TURNS = int(os.getenv("MAX_TURNS", "8"))
MAX_REPLY_CHARS = 320
NO_TIME_PREFERENCE = "no preference given"

# --- Morning digest ---
DIGEST_TO_EMAIL = os.getenv("DIGEST_TO_EMAIL", "")
DIGEST_FROM_EMAIL = os.getenv("DIGEST_FROM_EMAIL", "onboarding@resend.dev")
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")

# Where to forward calls that come in during business hours.
# Leave unset during development so every call takes the after-hours path.
FORWARD_TO_NUMBER = os.getenv("FORWARD_TO_NUMBER")


def is_open(now: datetime | None = None) -> bool:
    """Return True if the business is currently open.

    Timezone-aware on purpose. A naive datetime.now() would use the
    server's clock, which on Railway is UTC -- so a 9am-5pm business
    would look closed all day.
    """
    now = now.astimezone(BUSINESS_TIMEZONE) if now else datetime.now(BUSINESS_TIMEZONE)
    if now.weekday() not in BUSINESS_DAYS:
        return False
    return BUSINESS_OPEN <= now.time() < BUSINESS_CLOSE