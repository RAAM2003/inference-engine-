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


def create_account(email: str, display_name: str, password: str) -> tuple[dict, bool]:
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
            user["google_sub"] = google_sub
            if display_name and not user.get("display_name"):
                user["display_name"] = display_name[:60]
            return _public_user(user), False

        if not allow_create:
            raise PermissionError("New account registration is disabled")
        now = datetime.now(timezone.utc).isoformat()
        user = {
            "id": uuid4().hex,
            "email": email,
            "display_name": display_name[:60] or email.split("@", 1)[0],
            "password_hash": None,
            "google_sub": google_sub,
            "created_at": now,
            "password_updated_at": None,
        }
        db["users"][user["id"]] = user
        return _public_user(user), len(db["users"]) == 1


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
        try:
            valid = _hasher.verify(user["password_hash"], current_password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            valid = False
        if not valid:
            return False
        now = datetime.now(timezone.utc).isoformat()
        user["password_hash"] = _hasher.hash(new_password)
        user["password_updated_at"] = now
        # Revoke every existing session after a password change.
        db["sessions"] = {key: value for key, value in db["sessions"].items() if value["user_id"] != user_id}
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
