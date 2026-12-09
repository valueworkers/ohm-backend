import secrets
import time
import requests

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.mail import EmailMultiAlternatives, send_mail
from django.db import connection
from django.db.models import Q
from django.utils.module_loading import import_string
from django.template.loader import render_to_string

User = get_user_model()

OTP_TTL_SECONDS = 300
OTP_MAX_ATTEMPTS = 5

OTP_EMAIL_CONFIG = {
    "password_reset": ("Your OHM password reset code", "accounts/password_reset_otp.html"),
    "login":          ("Your OHM login code",          "accounts/otp-login.html"),
    "signup":         ("Verify your OHM account",      "accounts/otp-login.html"),
}
DEFAULT_OTP_EMAIL = ("Your OHM verification code", "accounts/otp-login.html")

OTP_EXPIRY_MINUTES = OTP_TTL_SECONDS // 60
FAST2SMS_OTP_URL = "https://www.fast2sms.com/dev/otp/send"


# ---------- user lookup / eligibility ----------

def find_user(username):
    """Resolve a user by email or mobile number. Returns None if missing or ambiguous."""
    username = username.strip()
    matches = User.objects.filter(Q(email__iexact=username) | Q(mobile_number=username))
    return matches.first() if matches.count() == 1 else None


def has_password(user):
    """True only if the user has a real, usable password (not None, '' or '!...')."""
    return bool(user.password) and user.has_usable_password()



# ---------- SMS OTP ----------
def send_fast2sms_otp(*, phone, code, purpose):
    """Send the issued OTP through Fast2SMS."""
    auth_key = getattr(settings, "FAST2SMS_AUTH_KEY", "").strip()
    otp_id = getattr(settings, "FAST2SMS_OTP_ID", "").strip()
    if not auth_key or not otp_id:
        raise ImproperlyConfigured("Configure FAST2SMS_AUTH_KEY and FAST2SMS_OTP_ID to send SMS OTPs.")

    mobile = "".join(character for character in str(phone) if character.isdigit())
    if len(mobile) == 12 and mobile.startswith("91"):
        mobile = mobile[2:]
    if len(mobile) != 10:
        raise ValidationError("Fast2SMS requires a valid 10-digit Indian mobile number.")

    response = requests.post(
        FAST2SMS_OTP_URL,
        json={"mobile": mobile, "otp_id": otp_id, "otp_expiry": 5, "otp_length": 6, "otp": code},
        headers={"authorization": auth_key, "Content-Type": "application/json"},
        timeout=10,
    )
    response.raise_for_status()
    try:
        result = response.json()
    except ValueError as exc:
        raise RuntimeError("Fast2SMS returned an invalid response.") from exc
    if result.get("return") is not True:
        raise RuntimeError("Fast2SMS rejected the OTP delivery request.")


def _otp_key(user, purpose):
    # User IDs repeat across schemas, so include the active schema in the key.
    return f"otp:{connection.schema_name}:{user.pk}:{purpose}"


def _send_otp(user, username, code, purpose):
    if "@" in username:
        subject, template = OTP_EMAIL_CONFIG.get(purpose, DEFAULT_OTP_EMAIL)
        purpose_display = purpose.replace("_", " ")
        context = {
            "code": code,
            "purpose": purpose,
            "purpose_display": purpose_display,
            "expiry_minutes": OTP_EXPIRY_MINUTES,
        }

        msg = EmailMultiAlternatives(
            subject=subject,
            body=f"Your {purpose_display} code is {code}. It expires in {OTP_EXPIRY_MINUTES} minutes.",
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", None),
            to=[user.email],
        )
        msg.attach_alternative(render_to_string(template, context), "text/html")
        msg.send(fail_silently=False)
        return

    backend_path = getattr(settings, "OHM_SMS_OTP_BACKEND", "")
    if not backend_path:
        raise ImproperlyConfigured("Configure OHM_SMS_OTP_BACKEND to send OTPs to phone numbers.")
    backend = import_string(backend_path)
    backend(phone=user.mobile_number, code=code, purpose=purpose)

def issue_otp(user, username, purpose):
    """Generate, store and send an OTP. Clears the stored challenge if sending fails."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    key = _otp_key(user, purpose)
    cache.set(
        key,
        {"code_hash": make_password(code), "attempts": 0, "expires_at": time.time() + OTP_TTL_SECONDS},
        timeout=OTP_TTL_SECONDS,
    )
    try:
        _send_otp(user, username, code, purpose)
    except Exception:
        cache.delete(key)
        raise


def _challenge_usable(challenge):
    return (
        challenge is not None
        and challenge["attempts"] < OTP_MAX_ATTEMPTS
        and challenge["expires_at"] > time.time()
    )


def consume_otp(user, purpose, code):
    """Verify an OTP. Single use, attempt-limited, and guarded against concurrent verifies."""
    key = _otp_key(user, purpose)
    if not _challenge_usable(cache.get(key)):
        return False
    lock_key = f"{key}:verify-lock"
    if not cache.add(lock_key, "1", timeout=5):
        return False
    try:
        challenge = cache.get(key)
        if not _challenge_usable(challenge):
            return False
        if check_password(code, challenge["code_hash"]):
            cache.delete(key)
            return True
        challenge["attempts"] += 1
        cache.set(key, challenge, timeout=max(1, int(challenge["expires_at"] - time.time())))
        return False
    finally:
        cache.delete(lock_key)
