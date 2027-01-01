import csv
import json
from datetime import UTC, datetime
import hashlib
import hmac
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

from cryptography.fernet import Fernet

from .settings import Settings, StaleChange


def _key(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return path.read_bytes()
    with os.fdopen(fd, "wb") as file:
        if os.name == "nt":
            row = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True)
            sid = next(csv.reader([row]))[1]
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
                           check=True, stdout=subprocess.DEVNULL)
        key = Fernet.generate_key()
        file.write(key)
        return key


def _hash(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3,
                          maxmem=64 * 1024**2).hex()


class Store:
    def __init__(self, data_dir: Path | None = None):
        folder = data_dir or Path(os.getenv("DIGEST_DATA_DIR", Path.home() / ".daily-digest"))
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db_path = folder / "digest.sqlite"
        self.cipher = Fernet(_key(folder / "digest.key"))
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS runs (key TEXT PRIMARY KEY, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS seen (url TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS history
                       (topic INTEGER, stamp REAL, events TEXT, PRIMARY KEY(topic, stamp))""")
            db.execute("CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, body TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS secrets (name TEXT PRIMARY KEY, value BLOB)")
            db.execute("INSERT OR IGNORE INTO settings VALUES (1, ?)", (Settings().model_dump_json(),))

    def load(self) -> Settings:
        with closing(sqlite3.connect(self.db_path)) as db:
            return Settings.model_validate_json(db.execute("SELECT body FROM settings WHERE id=1").fetchone()[0])

    def save(self, settings: Settings) -> Settings:
        updated = Settings.model_validate(settings.model_dump())
        updated.version += 1
        with closing(sqlite3.connect(self.db_path)) as db, db:
            result = db.execute(
                "UPDATE settings SET body=? WHERE id=1 AND json_extract(body, '$.version')=?",
                (updated.model_dump_json(), settings.version),
            )
            if not result.rowcount:
                raise StaleChange("Settings changed. Review the latest values first.")
        return updated

    def get_secret(self, name: str) -> str | None:
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute("SELECT value FROM secrets WHERE name=?", (name,)).fetchone()
        return self.cipher.decrypt(row[0]).decode() if row else None

    def set_secret(self, name: str, value: str | None):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            if value is None:
                db.execute("DELETE FROM secrets WHERE name=?", (name,))
                return
            if name == "page_password":
                salt = os.urandom(16)
                value = salt.hex() + "." + _hash(value, salt)
            db.execute("INSERT OR REPLACE INTO secrets VALUES (?, ?)",
                       (name, self.cipher.encrypt(value.encode())))

    def verify_password(self, password: str) -> bool:
        saved = self.get_secret("page_password")
        if not saved:
            return False
        salt, digest = saved.split(".")
        return hmac.compare_digest(digest, _hash(password, bytes.fromhex(salt)))

    def seen(self, url):
        with closing(sqlite3.connect(self.db_path)) as db:
            return bool(db.execute("SELECT 1 FROM seen WHERE url=?", (url,)).fetchone())

    def last_success(self, topic_id):
        with closing(sqlite3.connect(self.db_path)) as db:
            stamp = db.execute("SELECT max(stamp) FROM history WHERE topic=?", (topic_id,)).fetchone()[0]
            return datetime.fromtimestamp(stamp, UTC) if stamp is not None else None

    def recent_events(self, topic_id, now=None):
        cutoff = (now or datetime.now(UTC)).timestamp() - 14 * 86400
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute("SELECT stamp, events FROM history WHERE topic=? AND stamp>=? ORDER BY stamp DESC",
                              (topic_id, cutoff))
            return [dict(event, reported_at=datetime.fromtimestamp(stamp, UTC).isoformat())
                    for stamp, body in rows for event in json.loads(body)]

    def all_recent_events(self, now=None, limit=30):
        cutoff = (now or datetime.now(UTC)).timestamp() - 14 * 86400
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute("SELECT stamp, events FROM history WHERE stamp>=? ORDER BY stamp DESC",
                              (cutoff,))
            result = []
            for stamp, body in rows:
                when = datetime.fromtimestamp(stamp, UTC).isoformat()
                for event in json.loads(body):
                    result.append(dict(event, reported_at=when))
                    if len(result) >= limit:
                        return result
            return result

    def remember(self, digest):
        stamp = digest.created.timestamp()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("DELETE FROM history WHERE stamp < ?", (stamp - 14 * 86400,))
            db.executemany("INSERT OR IGNORE INTO seen VALUES (?)", [(url,) for url in digest.undated])
            for section in digest.sections:
                events = [dict(headline=e.headline, brief=e.brief, urls=[i.url for i in e.sources])
                          for e in section.events]
                db.execute("INSERT OR REPLACE INTO history VALUES (?, ?, ?)",
                           (section.topic.id, stamp, json.dumps(events)))

    def runs(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            return {key: json.loads(body) for key, body in db.execute("SELECT key, body FROM runs")}

    def save_run(self, key, state):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?)", (key, json.dumps(state)))
            db.execute("DELETE FROM runs WHERE json_extract(body, '$.finished') < ?",
                       (state["started"] - 14 * 86400,))

    def last_tick(self, now):
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS clock (id INTEGER PRIMARY KEY, stamp REAL)")
            row = db.execute("SELECT stamp FROM clock WHERE id=1").fetchone()
            db.execute("INSERT OR REPLACE INTO clock VALUES (1, ?)", (now.timestamp(),))
            return datetime.fromtimestamp(row[0], UTC) if row else now
