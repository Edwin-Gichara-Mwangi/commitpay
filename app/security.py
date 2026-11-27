"""Passwords, encryption of personal data at rest, lookup hashes and role checks."""
import base64
import hashlib
import hmac
import re
import secrets

import bcrypt
from cryptography.fernet import Fernet, InvalidToken

from .config import settings

# ---------------------------------------------------------------- passwords

def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode(), hashed.encode())
    except ValueError:
        return False


# ---------------------------------------------------------------- encryption

def _fernet() -> Fernet:
    key = settings.data_encryption_key
    if not key:
        # Derive a stable key from SECRET_KEY so development works out of the box.
        # Production deployments must set DATA_ENCRYPTION_KEY explicitly.
        key = base64.urlsafe_b64encode(hashlib.sha256(("enc:" + settings.secret_key).encode()).digest()).decode()
    return Fernet(key.encode())


def encrypt(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value: str | None) -> str | None:
    if not value:
        return value
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        return None


def lookup_hash(value: str | None) -> str | None:
    """Keyed hash so encrypted fields (phone, email) can still be searched for duplicates."""
    if not value:
        return None
    return hmac.new(settings.secret_key.encode(), value.encode(), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- normalisation

def normalize_phone(raw: str | None) -> str | None:
    """Return E.164-ish digits without '+'. Kenyan local numbers (07.., 01..) become 2547.., 2541.."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return None
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 10 and digits.startswith("0"):
        digits = "254" + digits[1:]
    elif len(digits) == 9 and digits[0] in "17":
        digits = "254" + digits
    return digits


def normalize_email(raw: str | None) -> str | None:
    return raw.strip().lower() if raw and raw.strip() else None


def normalize_name(raw: str | None) -> str:
    return re.sub(r"\s+", " ", (raw or "").strip().lower())


def mask_phone(phone: str | None) -> str:
    if not phone:
        return ""
    return phone[:5] + "***" + phone[-3:] if len(phone) > 8 else "***"


def new_token(n: int = 24) -> str:
    return secrets.token_urlsafe(n)


# ---------------------------------------------------------------- roles

ROLES = ("owner", "admin", "staff", "viewer")
ROLE_RANK = {"viewer": 0, "staff": 1, "admin": 2, "owner": 3}


def has_role(user_role: str, minimum: str) -> bool:
    return ROLE_RANK.get(user_role, -1) >= ROLE_RANK[minimum]


def encrypt_bytes(data: bytes) -> bytes:
    return _fernet().encrypt(data)


def decrypt_bytes(data: bytes) -> bytes:
    return _fernet().decrypt(data)


def sniff_file_type(data: bytes) -> str | None:
    """Accept only PDF, JPEG and PNG, judged by content rather than the name the uploader gave."""
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None
