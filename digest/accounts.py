import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .settings import Change, apply_change
from .store import Store, _hash

_USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")
_RESERVED = {"admin", "root", "system", "login", "logout", "register", "topics",
             "schedule", "ai", "delivery", "status", "setup"}


class AccountError(ValueError):
    pass


class Accounts:
    def __init__(self, admin_store: Store):
        self.admin_store = admin_store
        self.root_dir = admin_store.db_path.parent
        self.users_dir = self.root_dir / "users"
        self.db_path = self.root_dir / "accounts.sqlite"
        self._stores: dict[str, Store] = {}
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL,
                created_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS invites (
                code TEXT PRIMARY KEY,
                note TEXT NOT NULL,
                share_email INTEGER NOT NULL DEFAULT 0,
                share_ai INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                used_by TEXT,
                used_at REAL
            )""")
            cols = {row[1] for row in db.execute("PRAGMA table_info(invites)")}
            if "share_ai" not in cols:
                db.execute("ALTER TABLE invites ADD COLUMN share_ai INTEGER NOT NULL DEFAULT 0")

    def store_for(self, username: str) -> Store:
        if username == "admin":
            return self.admin_store
        user = username.strip().lower()
        if user not in self._stores:
            if not self.get_user(user):
                raise AccountError("User not found.")
            self._stores[user] = Store(self.users_dir / user)
        return self._stores[user]

    def all_stores(self) -> list[tuple[str, Store]]:
        result = [("admin", self.admin_store)]
        for row in self.list_users():
            result.append((row["username"], self.store_for(row["username"])))
        return result

    def get_user(self, username: str) -> dict | None:
        user = username.strip().lower()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM users WHERE username=?", (user,)).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT username, role, created_at FROM users ORDER BY created_at ASC").fetchall()
        return [dict(row) for row in rows]

    def verify(self, username: str, password: str) -> bool:
        user = (username or "admin").strip().lower()
        if user == "admin":
            return self.admin_store.verify_password(password)
        row = self.get_user(user)
        if not row:
            return False
        salt, digest = row["password_hash"].split(".")
        return hmac.compare_digest(digest, _hash(password, bytes.fromhex(salt)))

    def set_password(self, username: str, password: str):
        if not password or not password.strip():
            raise AccountError("Password cannot be empty.")
        user = username.strip().lower()
        if user == "admin":
            self.admin_store.set_secret("page_password", password)
            return
        salt = os.urandom(16)
        pw_hash = salt.hex() + "." + _hash(password, salt)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            cur = db.execute("UPDATE users SET password_hash=? WHERE username=?", (pw_hash, user))
            if not cur.rowcount:
                raise AccountError("User not found.")

    def create_invite(self, note: str = "", share_email: bool = False, share_ai: bool = False) -> str:
        code = secrets.token_urlsafe(9)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "INSERT INTO invites (code, note, share_email, share_ai, created_at) VALUES (?, ?, ?, ?, ?)",
                (code, note.strip(), int(bool(share_email)), int(bool(share_ai)), time.time()),
            )
        return code

    def list_invites(self) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM invites ORDER BY created_at DESC").fetchall()
        return [dict(row) for row in rows]

    def revoke_invite(self, code: str) -> bool:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            cur = db.execute("DELETE FROM invites WHERE code=? AND used_by IS NULL", (code.strip(),))
            return bool(cur.rowcount)

    def register(self, code: str, username: str, password: str) -> str:
        code = (code or "").strip()
        user = (username or "").strip().lower()
        if not _USERNAME_RE.fullmatch(user) or user in _RESERVED:
            raise AccountError("Username must be 2–32 lowercase letters, numbers, dashes, or underscores.")
        if not password or not password.strip():
            raise AccountError("Password cannot be empty.")
        salt = os.urandom(16)
        pw_hash = salt.hex() + "." + _hash(password, salt)
        now = time.time()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            invite = db.execute(
                "SELECT code, share_email, share_ai, used_by FROM invites WHERE code=?", (code,)
            ).fetchone()
            if not invite or invite[3] is not None:
                raise AccountError("Invalid or already-used invite code.")
            exists = db.execute("SELECT 1 FROM users WHERE username=?", (user,)).fetchone()
            if exists:
                raise AccountError("That username is already taken.")
            db.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'user', ?)",
                (user, pw_hash, now),
            )
            db.execute(
                "UPDATE invites SET used_by=?, used_at=? WHERE code=?",
                (user, now, code),
            )
            share_email = bool(invite[1])
            share_ai = bool(invite[2])
        user_store = self.store_for(user)
        if share_email:
            admin_email = self.admin_store.load().email
            admin_pw = self.admin_store.get_secret("email_password")
            if admin_email.username and admin_pw:
                apply_change(user_store, Change("set_email", None, {
                    "host": admin_email.host,
                    "port": admin_email.port,
                    "username": admin_email.username,
                    "to": "",
                }))
                user_store.set_secret("email_password", admin_pw)
        if share_ai:
            admin_ai = self.admin_store.load().ai
            compat_model = admin_ai.compatible_model or (admin_ai.model if admin_ai.kind == "compatible" else "")
            if admin_ai.base_url and compat_model:
                apply_change(user_store, Change("set_ai", None, {
                    "kind": "compatible",
                    "base_url": admin_ai.base_url,
                    "model": compat_model,
                    "compatible_model": compat_model,
                }))
                admin_key = self.admin_store.get_secret("ai_key")
                if admin_key:
                    user_store.set_secret("ai_key", admin_key)
        return user

    def delete_user(self, username: str) -> bool:
        user = username.strip().lower()
        if user == "admin":
            raise AccountError("Cannot delete the admin account.")
        with closing(sqlite3.connect(self.db_path)) as db, db:
            cur = db.execute("DELETE FROM users WHERE username=?", (user,))
            deleted = bool(cur.rowcount)
        self._stores.pop(user, None)
        return deleted
