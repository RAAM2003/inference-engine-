"""Local account and server-session storage with process-safe JSON writes."""

import fcntl
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerifyMismatchError, VerificationError

from app.config import get_settings

_thread_lock = threading.RLock()
_hasher = PasswordHasher(time_cost=2, memory_cost=19_456, parallelism=1, hash_len=32, salt_len=16, type=Type.ID)


def _auth_path() -> Path:
    return get_settings().data_dir / "auth" / "accounts.json"


@contextmanager
def _locked_db(write: bool = True):
    path = _auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with _thread_lock:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                try:
                    db = json.loads(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    db = {"users": {}, "sessions": {}, "rate_limits": {}}
                yield db
                if write:
                    fd, temporary = tempfile.mkstemp(prefix=".accounts.", suffix=".tmp", dir=path.parent)
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as handle:
                            json.dump(db, handle, ensure_ascii=False, indent=2)
                            handle.flush()
                            os.fsync(handle.fileno())
                        os.chmod(temporary, 0o600)
                        os.replace(temporary, path)
                    finally:
                        if os.path.exists(temporary):
                            os.unlink(temporary)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _public_user(user: dict) -> dict:
    result = {key: user[key] for key in ("id", "email", "display_name", "created_at") if key in user}
    result["email_verified"] = bool(user.get("email_verified", True))
    methods = []
    if user.get("password_hash"):
        methods.append("password")
    if user.get("google_sub"):
        methods.append("google")
    result["auth_methods"] = methods
    return result


def account_count() -> int:
    with _locked_db(write=False) as db:
        return len(db["users"])


def user_by_email(email: str) -> dict | None:
    normalized = email.strip().lower()
    with _locked_db(write=False) as db:
        user = next((entry for entry in db["users"].values() if entry["email"] == normalized), None)
        return _public_user(user) if user else None


def create_account(email: str, display_name: str, password: str, email_verified: bool = False) -> tuple[dict, bool]:
    password_hash = _hasher.hash(password)
    with _locked_db() as db:
        if any(user["email"] == email for user in db["users"].values()):
            raise FileExistsError("An account with this email already exists")
        now = datetime.now(timezone.utc).isoformat()
        user = {
            "id": uuid4().hex,
            "email": email,
            "display_name": display_name,
            "password_hash": password_hash,
            "email_verified": email_verified,
            "legacy_owner_candidate": len(db["users"]) == 0,
            "created_at": now,
            "password_updated_at": now,
        }
        db["users"][user["id"]] = user
        return _public_user(user), len(db["users"]) == 1


def create_or_get_google_account(email: str, display_name: str, google_sub: str, allow_create: bool) -> tuple[dict, bool]:
    with _locked_db() as db:
        user = next((entry for entry in db["users"].values() if entry.get("google_sub") == google_sub), None)
        if user:
            other = next((entry for entry in db["users"].values() if entry["email"] == email and entry["id"] != user["id"]), None)
            if other:
                raise FileExistsError("This Google email is already linked to another account")
            user["email"] = email
            if display_name:
                user["display_name"] = display_name[:60]
            return _public_user(user), False

        user = next((entry for entry in db["users"].values() if entry["email"] == email), None)
        if user:
            if user.get("google_sub") and user["google_sub"] != google_sub:
                raise FileExistsError("A different Google account is already linked to this email")
            raise FileExistsError("An account already uses this email. Sign in using the method already connected to that account.")

        if not allow_create:
            raise PermissionError("New account registration is disabled")
        now = datetime.now(timezone.utc).isoformat()
        user = {
            "id": uuid4().hex,
            "email": email,
            "display_name": display_name[:60] or email.split("@", 1)[0],
            "password_hash": None,
            "google_sub": google_sub,
            "email_verified": True,
            "created_at": now,
            "password_updated_at": None,
        }
        db["users"][user["id"]] = user
        return _public_user(user), len(db["users"]) == 1


def issue_action_token(user_id: str, purpose: str, ttl_seconds: int = 1800) -> str:
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    with _locked_db() as db:
        db.setdefault("action_tokens", {})
        db["action_tokens"] = {key: value for key, value in db["action_tokens"].items() if value["expires_at"] > now}
        db["action_tokens"] = {
            key: value for key, value in db["action_tokens"].items()
            if value["user_id"] != user_id or value["purpose"] != purpose
        }
        db["action_tokens"][digest] = {"user_id": user_id, "purpose": purpose, "expires_at": now + ttl_seconds}
    return token


def verify_email_token(token: str) -> tuple[dict, bool] | None:
    if not token or len(token) > 256:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    with _locked_db() as db:
        record = db.setdefault("action_tokens", {}).pop(digest, None)
        if not record or record["purpose"] != "verify_email" or record["expires_at"] <= now:
            return None
        user = db["users"].get(record["user_id"])
        if not user:
            return None
        user["email_verified"] = True
        was_first = bool(user.pop("legacy_owner_candidate", False)) and len(db["users"]) == 1
        return _public_user(user), was_first


def user_needing_verification(email: str) -> dict | None:
    with _locked_db(write=False) as db:
        user = next((entry for entry in db["users"].values() if entry["email"] == email), None)
        if not user or user.get("email_verified", True):
            return None
        return _public_user(user)


def user_for_password_reset(email: str) -> dict | None:
    with _locked_db(write=False) as db:
        user = next((entry for entry in db["users"].values() if entry["email"] == email), None)
        if not user or not user.get("password_hash") or not user.get("email_verified", True):
            return None
        return _public_user(user)


def reset_password(token: str, new_password: str) -> bool:
    if not token or len(token) > 256:
        return False
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    with _locked_db() as db:
        record = db.setdefault("action_tokens", {}).pop(digest, None)
        if not record or record["purpose"] != "reset_password" or record["expires_at"] <= now:
            return False
        user = db["users"].get(record["user_id"])
        if not user or not user.get("email_verified", True):
            return False
        user["password_hash"] = _hasher.hash(new_password)
        user["password_updated_at"] = datetime.now(timezone.utc).isoformat()
        db["sessions"] = {key: value for key, value in db["sessions"].items() if value["user_id"] != user["id"]}
        db["action_tokens"] = {key: value for key, value in db["action_tokens"].items() if value["user_id"] != user["id"]}
        return True


def issue_google_nonce() -> str:
    nonce = secrets.token_urlsafe(32)
    digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
    now = time.time()
    with _locked_db() as db:
        db.setdefault("google_nonces", {})
        db["google_nonces"] = {key: value for key, value in db["google_nonces"].items() if value > now}
        db["google_nonces"][digest] = now + 300
    return nonce


def consume_google_nonce(nonce: str) -> bool:
    if not nonce or len(nonce) > 256:
        return False
    digest = hashlib.sha256(nonce.encode("utf-8")).hexdigest()
    now = time.time()
    with _locked_db() as db:
        expires_at = db.setdefault("google_nonces", {}).pop(digest, None)
        db["google_nonces"] = {key: value for key, value in db["google_nonces"].items() if value > now}
        return expires_at is not None and expires_at > now


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    return _hasher.hash(secrets.token_urlsafe(32))


def verify_credentials(email: str, password: str) -> dict | None:
    with _locked_db() as db:
        user = next((entry for entry in db["users"].values() if entry["email"] == email), None)
        encoded = user.get("password_hash") if user else None
        has_password = bool(encoded)
        encoded = encoded or _dummy_password_hash()
        try:
            valid = _hasher.verify(encoded, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            valid = False
        if not user or not has_password or not valid:
            return None
        if _hasher.check_needs_rehash(encoded):
            user["password_hash"] = _hasher.hash(password)
            user["password_updated_at"] = datetime.now(timezone.utc).isoformat()
        return _public_user(user)


def update_profile(user_id: str, display_name: str) -> dict | None:
    with _locked_db() as db:
        user = db["users"].get(user_id)
        if user is None:
            return None
        user["display_name"] = display_name
        return _public_user(user)


def change_password(user_id: str, current_password: str, new_password: str) -> bool:
    with _locked_db() as db:
        user = db["users"].get(user_id)
        if user is None:
            return False
        password_hash = user.get("password_hash")
        if not password_hash:
            return False
        try:
            valid = _hasher.verify(password_hash, current_password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            valid = False
        if not valid:
            return False
        now = datetime.now(timezone.utc).isoformat()
        user["password_hash"] = _hasher.hash(new_password)
        user["password_updated_at"] = now
        # Revoke every existing session after a password change.
        db["sessions"] = {key: value for key, value in db["sessions"].items() if value["user_id"] != user_id}
        db["action_tokens"] = {key: value for key, value in db.get("action_tokens", {}).items() if value["user_id"] != user_id}
        return True


def issue_session(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    with _locked_db() as db:
        db["sessions"] = {key: value for key, value in db["sessions"].items() if value["expires_at"] > now}
        db["sessions"][digest] = {
            "user_id": user_id,
            "created_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "expires_at": now + get_settings().session_ttl_seconds,
        }
    return token


def user_for_session(token: str | None) -> dict | None:
    if not token or len(token) > 256:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _locked_db(write=False) as db:
        session = db["sessions"].get(digest)
        if session is None:
            return None
        if session["expires_at"] <= time.time():
            return None
        user = db["users"].get(session["user_id"])
        return _public_user(user) if user else None


def revoke_session(token: str | None) -> None:
    if not token or len(token) > 256:
        return
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with _locked_db() as db:
        db["sessions"].pop(digest, None)


def consume_rate_limit(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    now = time.time()
    with _locked_db() as db:
        bucket = db["rate_limits"].get(key)
        if not bucket or bucket["reset_at"] <= now:
            bucket = {"count": 0, "reset_at": now + window_seconds}
            db["rate_limits"][key] = bucket
        bucket["count"] += 1
        allowed = bucket["count"] <= limit
        retry_after = max(1, int(bucket["reset_at"] - now))
        # Keep the auth file bounded as old rate-limit windows expire.
        db["rate_limits"] = {name: value for name, value in db["rate_limits"].items() if value["reset_at"] > now}
        return allowed, retry_after


def create_api_key(user_id: str, name: str, expires_in_days: int) -> tuple[str, dict]:
    raw_key = "infk_" + secrets.token_urlsafe(32)
    key_id = uuid4().hex
    now = time.time()
    expires_at = now + expires_in_days * 86400
    record = {
        "id": key_id,
        "user_id": user_id,
        "name": name.strip()[:60],
        "key_hash": hashlib.sha256(raw_key.encode("utf-8")).hexdigest(),
        "created_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "expires_at": datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
        "expires_at_epoch": expires_at,
    }
    with _locked_db() as db:
        user = db["users"].get(user_id)
        if user is None:
            raise KeyError("Account not found")
        keys = db.setdefault("api_keys", {})
        keys[key_id] = record
    return raw_key, {key: value for key, value in record.items() if key not in {"key_hash", "user_id", "expires_at_epoch"}}


def user_for_api_key(raw_key: str | None) -> dict | None:
    if not raw_key or len(raw_key) > 256 or not raw_key.startswith("infk_"):
        return None
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    now = time.time()
    with _locked_db(write=False) as db:
        record = next((item for item in db.get("api_keys", {}).values() if item.get("key_hash") == digest), None)
        if not record or record.get("expires_at_epoch", 0) <= now:
            return None
        user = db["users"].get(record["user_id"])
        return _public_user(user) if user else None


def list_api_keys(user_id: str) -> list[dict]:
    with _locked_db(write=False) as db:
        records = [
            {key: value for key, value in record.items() if key not in {"key_hash", "user_id", "expires_at_epoch"}}
            for record in db.get("api_keys", {}).values()
            if record.get("user_id") == user_id
        ]
    return sorted(records, key=lambda item: item.get("created_at", ""), reverse=True)


def revoke_api_key(user_id: str, key_id: str) -> bool:
    with _locked_db() as db:
        record = db.setdefault("api_keys", {}).get(key_id)
        if not record or record.get("user_id") != user_id:
            return False
        del db["api_keys"][key_id]
        return True
