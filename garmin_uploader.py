"""Garmin Connect authentication and FIT upload wrapper.

Uses garminconnect>=0.3.22 (which uses curl_cffi TLS impersonation to support
Garmin's 2026 SSO/WAF flow, MFA, and persistent refreshable tokens without
storing plaintext passwords).

Supports two upload modes:
- "import" (default): Uses Garmin Connect's import endpoint via
  Garmin.import_activity(), which marks activities as imports so Garmin does
  not forward them to Strava.
- "standard": Uses Garmin.upload_activity() (device-sync style upload).
"""

from __future__ import annotations

import getpass
import logging
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectConsentRequiredError,
    GarminConnectTooManyRequestsError,
)

log = logging.getLogger("mw2garmin")

TOKEN_FILENAME = "garmin_tokens.json"
UPLOAD_MODES = ("import", "standard")


class GarminAuthError(RuntimeError):
    """Raised when Garmin authentication or saved tokens fail."""


class DuplicateActivityError(RuntimeError):
    """Raised when Garmin Connect reports an activity already exists (HTTP 409)."""


class GarminUploadError(RuntimeError):
    """Raised when uploading a FIT file to Garmin Connect fails."""


def has_saved_tokens(token_dir: Path) -> bool:
    """Return True if a saved garminconnect token file exists."""
    return (token_dir / TOKEN_FILENAME).is_file()


def clear_saved_tokens(token_dir: Path) -> bool:
    """Delete cached Garmin tokens if present. Returns True if a file was removed."""
    token_file = token_dir / TOKEN_FILENAME
    if token_file.exists():
        token_file.unlink()
        return True
    return False


def login_interactive(token_dir: Path, is_cn: bool = False) -> str:
    """Authenticate interactively with Garmin Connect (supports MFA) and cache tokens."""
    email = input("Garmin Connect email: ").strip()
    if not email:
        raise GarminAuthError("Email cannot be empty.")

    password = getpass.getpass("Garmin Connect password: ")
    if not password:
        raise GarminAuthError("Password cannot be empty.")

    token_dir.mkdir(parents=True, exist_ok=True)

    def _prompt_mfa() -> str:
        return input("Garmin MFA verification code: ").strip()

    client = Garmin(email, password, is_cn=is_cn, prompt_mfa=_prompt_mfa)
    try:
        client.login(str(token_dir))
    except GarminConnectTooManyRequestsError as exc:
        raise GarminAuthError(
            "Garmin rate-limited this login attempt (HTTP 429). Wait a few minutes and try again."
        ) from exc
    except GarminConnectAuthenticationError as exc:
        raise GarminAuthError(f"Garmin authentication failed: {exc}") from exc
    except Exception as exc:
        raise GarminAuthError(f"Garmin login error: {exc}") from exc

    # Ensure tokens are persisted even if login loaded via fallback strategy.
    if not has_saved_tokens(token_dir):
        client.client.dump(str(token_dir))

    display = client.full_name or client.display_name or email
    log.info("Authenticated as %s and saved tokens to %s", display, token_dir)
    return display


def _is_duplicate_error(exc: Exception) -> bool:
    """Return True if an exception indicates a Garmin HTTP 409 duplicate activity."""
    resp = getattr(exc, "response", None)
    if resp is not None and getattr(resp, "status_code", None) == 409:
        return True
    cause = getattr(exc, "__cause__", None)
    if cause is not None:
        cause_resp = getattr(cause, "response", None)
        if cause_resp is not None and getattr(cause_resp, "status_code", None) == 409:
            return True
    msg = str(exc).lower()
    return "409" in msg or "duplicate" in msg or "already exists" in msg


def _response_reports_duplicate(result: Any) -> bool:
    """Check a Garmin detailedImportResult JSON payload for duplicate failures."""
    if not isinstance(result, dict):
        return False
    detailed = result.get("detailedImportResult")
    if not isinstance(detailed, dict):
        return False
    failures = detailed.get("failures") or []
    for failure in failures:
        if not isinstance(failure, dict):
            continue
        for message in failure.get("messages") or []:
            content = str(message.get("content", "")).lower() if isinstance(message, dict) else str(message).lower()
            code = message.get("code") if isinstance(message, dict) else None
            if code == 202 or "duplicate" in content:
                return True
    return False


def upload_fit(
    fit_path: Path,
    token_dir: Path,
    upload_mode: str = "import",
    is_cn: bool = False,
) -> dict[str, Any]:
    """Upload a patched FIT file to Garmin Connect using cached tokens.

    Args:
        fit_path: Path to the .fit file to upload.
        token_dir: Directory containing garmin_tokens.json.
        upload_mode: "import" (no Strava re-export) or "standard".
        is_cn: Set True for Garmin Connect China (garmin.cn).

    Returns:
        Parsed JSON response dict from Garmin Connect.

    Raises:
        GarminAuthError: If tokens are missing, expired, or rejected.
        DuplicateActivityError: If Garmin reports the activity already exists.
        GarminUploadError: For any other upload failure.
    """
    if upload_mode not in UPLOAD_MODES:
        raise ValueError(f"Invalid upload_mode '{upload_mode}'. Choose from: {UPLOAD_MODES}")

    if not has_saved_tokens(token_dir):
        raise GarminAuthError(
            f"No Garmin tokens found in {token_dir}. Run `python sync_daemon.py --login` first."
        )

    client = Garmin(is_cn=is_cn)
    try:
        client.login(str(token_dir))
    except GarminConnectAuthenticationError as exc:
        raise GarminAuthError(
            f"Saved Garmin tokens were rejected. Re-run `python sync_daemon.py --login`. Details: {exc}"
        ) from exc
    except Exception as exc:
        raise GarminUploadError(f"Failed to resume Garmin session: {exc}") from exc

    try:
        if upload_mode == "import":
            result = client.import_activity(str(fit_path))
        else:
            raw = client.upload_activity(str(fit_path))
            result = raw.json() if hasattr(raw, "json") else (raw if isinstance(raw, dict) else {"result": raw})
    except GarminConnectConsentRequiredError as exc:
        raise GarminUploadError(
            "Garmin Connect requires upload consent on your account. "
            "Open connect.garmin.com -> Account Settings -> Data Management -> Enable Device Upload, "
            f"then retry. Details: {exc}"
        ) from exc
    except GarminConnectConnectionError as exc:
        if _is_duplicate_error(exc):
            raise DuplicateActivityError(f"Activity already exists on Garmin Connect: {fit_path.name}") from exc
        raise GarminUploadError(f"Garmin upload failed: {exc}") from exc
    except Exception as exc:
        if _is_duplicate_error(exc):
            raise DuplicateActivityError(f"Activity already exists on Garmin Connect: {fit_path.name}") from exc
        raise GarminUploadError(f"Unexpected upload error: {exc}") from exc

    if _response_reports_duplicate(result):
        raise DuplicateActivityError(f"Activity already exists on Garmin Connect: {fit_path.name}")

    return result if isinstance(result, dict) else {"result": result}
