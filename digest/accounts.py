import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .settings import Change, Topic, apply_change
from .store import Store, _hash

_USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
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
                created_at REAL NOT NULL,
                shared_ai INTEGER NOT NULL DEFAULT 0
            )""")
            user_cols = {row[1] for row in db.execute("PRAGMA table_info(users)")}
            if "shared_ai" not in user_cols:
                db.execute("ALTER TABLE users ADD COLUMN shared_ai INTEGER NOT NULL DEFAULT 0")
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
            db.execute("""CREATE TABLE IF NOT EXISTS ai_codes (
                code TEXT PRIMARY KEY,
                note TEXT NOT NULL,
                created_at REAL NOT NULL,
                used_by TEXT,
                used_at REAL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS shared_topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author TEXT NOT NULL,
                name TEXT NOT NULL,
                note TEXT NOT NULL,
                subtopics TEXT NOT NULL,
                created_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS pending_signups (
                email TEXT PRIMARY KEY,
                password_hash TEXT NOT NULL,
                code TEXT NOT NULL,
                expires_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                sent_at REAL NOT NULL
            )""")

    def _folder_name(self, username: str) -> str:
        if "@" in username:
            return "u-" + hashlib.sha256(username.encode()).hexdigest()[:16]
        return username

    def store_for(self, username: str) -> Store:
        if username == "admin":
            return self.admin_store
        user = username.strip().lower()
        if user not in self._stores:
            if not self.get_user(user):
                raise AccountError("User not found.")
            self._stores[user] = Store(self.users_dir / self._folder_name(user))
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
            rows = db.execute("SELECT username, role, created_at, shared_ai FROM users ORDER BY created_at ASC").fetchall()
        return [dict(row) for row in rows]

    def has_shared_ai(self, username: str) -> bool:
        if username == "admin":
            return True
        row = self.get_user(username)
        return bool(row and row.get("shared_ai"))

    def set_shared_ai(self, username: str, enabled: bool) -> bool:
        user = username.strip().lower()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            cur = db.execute("UPDATE users SET shared_ai=? WHERE username=?", (int(bool(enabled)), user))
            return bool(cur.rowcount)

    def create_ai_code(self, note: str = "") -> str:
        code = "ai-" + secrets.token_urlsafe(8)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO ai_codes (code, note, created_at) VALUES (?, ?, ?)",
                       (code, note.strip(), time.time()))
        return code

    def list_ai_codes(self) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM ai_codes ORDER BY created_at DESC").fetchall()
        return [dict(row) for row in rows]

    def revoke_ai_code(self, code: str) -> bool:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            cur = db.execute("DELETE FROM ai_codes WHERE code=? AND used_by IS NULL", (code.strip(),))
            return bool(cur.rowcount)

    def redeem_ai_code(self, username: str, code: str) -> bool:
        user = username.strip().lower()
        code = (code or "").strip()
        if not code:
            raise AccountError("Enter a shared AI access code.")
        now = time.time()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT code, used_by FROM ai_codes WHERE code=?", (code,)).fetchone()
            if not row or row[1] is not None:
                raise AccountError("Invalid or already-used AI access code.")
            cur = db.execute("UPDATE users SET shared_ai=1 WHERE username=?", (user,))
            if not cur.rowcount:
                raise AccountError("User not found.")
            db.execute("UPDATE ai_codes SET used_by=?, used_at=? WHERE code=?", (user, now, code))
        return True

    def share_topic(self, author: str, topic: Topic) -> int:
        subs = [s.name for s in topic.subtopics]
        with closing(sqlite3.connect(self.db_path)) as db, db:
            cur = db.execute(
                "INSERT INTO shared_topics (author, name, note, subtopics, created_at) VALUES (?, ?, ?, ?, ?)",
                (author, topic.name, topic.note, json.dumps(subs), time.time()),
            )
            return cur.lastrowid

    def list_shared_topics(self) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM shared_topics ORDER BY created_at DESC").fetchall()
        return [dict(row, subtopics=json.loads(row["subtopics"])) for row in rows]

    def get_shared_topic(self, topic_id: int) -> dict | None:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM shared_topics WHERE id=?", (topic_id,)).fetchone()
        return dict(row, subtopics=json.loads(row["subtopics"])) if row else None

    def delete_shared_topic(self, topic_id: int, requester: str) -> bool:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            if requester == "admin":
                cur = db.execute("DELETE FROM shared_topics WHERE id=?", (topic_id,))
            else:
                cur = db.execute("DELETE FROM shared_topics WHERE id=? AND author=?", (topic_id, requester))
            return bool(cur.rowcount)

    def start_email_signup(self, email: str, password: str) -> str:
        addr = (email or "").strip().lower()
        if not _EMAIL_RE.fullmatch(addr):
            raise AccountError("Enter a valid email address.")
        if not password or not password.strip():
            raise AccountError("Password cannot be empty.")
        if self.get_user(addr):
            raise AccountError("An account with that email already exists.")
        salt = os.urandom(16)
        pw_hash = salt.hex() + "." + _hash(password, salt)
        code = f"{secrets.randbelow(1_000_000):06d}"
        now = time.time()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO pending_signups (email, password_hash, code, expires_at, attempts, sent_at) VALUES (?, ?, ?, ?, 0, ?)",
                (addr, pw_hash, code, now + 900, now),
            )
        return code

    def verify_email_signup(self, email: str, code: str) -> str:
        addr = (email or "").strip().lower()
        code = (code or "").strip()
        now = time.time()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT password_hash, code, expires_at, attempts FROM pending_signups WHERE email=?",
                (addr,),
            ).fetchone()
            if not row or now > row[2]:
                raise AccountError("Verification code expired. Please sign up again.")
            if row[3] >= 5:
                db.execute("DELETE FROM pending_signups WHERE email=?", (addr,))
                raise AccountError("Too many attempts. Please sign up again.")
            if not hmac.compare_digest(row[1], code):
                db.execute("UPDATE pending_signups SET attempts=attempts+1 WHERE email=?", (addr,))
                raise AccountError("Incorrect verification code.")
            if db.execute("SELECT 1 FROM users WHERE username=?", (addr,)).fetchone():
                db.execute("DELETE FROM pending_signups WHERE email=?", (addr,))
                raise AccountError("An account with that email already exists.")
            db.execute(
                "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'user', ?)",
                (addr, row[0], now),
            )
            db.execute("DELETE FROM pending_signups WHERE email=?", (addr,))
        user_store = self.store_for(addr)
        apply_change(user_store, Change("set_email", None, {"to": addr}))
        return addr

    def get_or_create_google_user(self, email: str) -> str:
        addr = (email or "").strip().lower()
        if not _EMAIL_RE.fullmatch(addr):
            raise AccountError("Google did not return a valid email address.")
        if self.get_user(addr):
            return addr
        salt = os.urandom(16)
        pw_hash = salt.hex() + "." + _hash(secrets.token_urlsafe(32), salt)
        now = time.time()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO users (username, password_hash, role, created_at) VALUES (?, ?, 'user', ?)",
                (addr, pw_hash, now),
            )
        user_store = self.store_for(addr)
        if not user_store.load().email.to:
            apply_change(user_store, Change("set_email", None, {"to": addr}))
        return addr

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
