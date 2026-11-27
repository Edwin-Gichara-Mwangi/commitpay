"""Application settings, read from environment variables (and an optional .env file)."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env = BASE_DIR / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #")[0].strip()
        os.environ.setdefault(k.strip(), v)


_load_dotenv()


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


class Settings:
    database_url = _get("DATABASE_URL", f"sqlite:///{BASE_DIR / 'data' / 'commitpay.db'}")
    secret_key = _get("SECRET_KEY", "dev-insecure-secret-change-me")
    data_encryption_key = _get("DATA_ENCRYPTION_KEY", "")
    scheduler_interval = int(_get("SCHEDULER_INTERVAL_SECONDS", "60") or 0)

    anthropic_api_key = _get("ANTHROPIC_API_KEY", "")
    ai_model = _get("AI_MODEL", "claude-opus-5-5")

    mpesa_env = _get("MPESA_ENV", "sandbox")
    mpesa_consumer_key = _get("MPESA_CONSUMER_KEY", "")
    mpesa_consumer_secret = _get("MPESA_CONSUMER_SECRET", "")
    mpesa_allowed_ips = [ip.strip() for ip in _get("MPESA_ALLOWED_IPS", "").split(",") if ip.strip()]

    whatsapp_token = _get("WHATSAPP_TOKEN", "")
    whatsapp_phone_number_id = _get("WHATSAPP_PHONE_NUMBER_ID", "")
    whatsapp_app_secret = _get("WHATSAPP_APP_SECRET", "")
    whatsapp_verify_token = _get("WHATSAPP_VERIFY_TOKEN", "change-me")
    whatsapp_api_version = _get("WHATSAPP_API_VERSION", "v21.0")
    public_base_url = _get("PUBLIC_BASE_URL", "http://localhost:8000")

    # SMS fallback via Africa's Talking. Empty API key = simulated sending
    at_username = _get("AT_USERNAME", "sandbox")
    at_api_key = _get("AT_API_KEY", "")
    at_sender_id = _get("AT_SENDER_ID", "")
    at_env = _get("AT_ENV", "sandbox")

    # Lipa na M-Pesa Online (STK push) passkey for the business Paybill
    mpesa_passkey = _get("MPESA_PASSKEY", "")
    # Platform (the company selling CommitPay subscriptions)
    platform_name = _get("PLATFORM_NAME", "CommitPay")
    platform_paybill = _get("PLATFORM_PAYBILL", "")
    platform_passkey = _get("PLATFORM_PASSKEY", "")
    platform_admin_emails = [e.strip().lower() for e in _get("PLATFORM_ADMIN_EMAILS", "").split(",") if e.strip()]
    allow_signup = _get("ALLOW_SIGNUP", "true").lower() in ("1", "true", "yes")

    evidence_dir = _get("EVIDENCE_DIR", str(BASE_DIR / "data" / "evidence"))
    evidence_max_mb = int(_get("EVIDENCE_MAX_MB", "10") or 10)

    @property
    def mpesa_base_url(self) -> str:
        return "https://api.safaricom.co.ke" if self.mpesa_env == "production" else "https://sandbox.safaricom.co.ke"


settings = Settings()
