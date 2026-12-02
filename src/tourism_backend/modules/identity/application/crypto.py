from base64 import urlsafe_b64encode
from hashlib import sha256
from hmac import compare_digest, digest
from secrets import token_urlsafe
from typing import Literal
from uuid import UUID

_OtpFlow = Literal["login", "phone-change"]
_OTP_DIGEST_PREFIX = "v1:"


def digest_token(raw: str) -> str:
    return sha256(raw.encode("utf-8")).hexdigest()


def digest_matches(raw: str, expected_digest: str) -> bool:
    return compare_digest(digest_token(raw), expected_digest)


def digest_otp(raw: str, *, key: str, challenge_id: UUID, flow: _OtpFlow) -> str:
    # Derive a separate key from JWT's configured secret. Rotation invalidates pending OTPs.
    otp_key = digest(key.encode(), b"crimeatrip/identity/otp-code/v1", "sha256")
    message = flow.encode() + b"\x00" + challenge_id.bytes + raw.encode()
    mac = urlsafe_b64encode(digest(otp_key, message, "sha256")).rstrip(b"=")
    return _OTP_DIGEST_PREFIX + mac.decode("ascii")


def otp_matches(
    raw: str,
    expected_digest: str,
    *,
    key: str,
    challenge_id: UUID,
    flow: _OtpFlow,
) -> bool:
    if expected_digest.startswith(_OTP_DIGEST_PREFIX):
        actual_digest = digest_otp(raw, key=key, challenge_id=challenge_id, flow=flow)
        return compare_digest(actual_digest.encode(), expected_digest.encode())
    # Allow legacy live challenges during rollout. Both callers enforce the five-minute TTL.
    return expected_digest.isascii() and digest_matches(raw, expected_digest)


def new_refresh_token() -> str:
    return token_urlsafe(48)


def new_otp_code() -> str:
    # Cryptographically random 4-digit code for future SMS delivery.
    from secrets import randbelow

    return f"{randbelow(10_000):04d}"
