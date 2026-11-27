"""Private controller registry, independent of every ML Studio application DB."""

import hashlib
import math
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
COOKIE = "mlstudio_runtime"


@dataclass(frozen=True)
class Settings:
    state_dir: Path = Path.home() / ".mlstudio-controller"
    origin: str = "http://127.0.0.1:8090"
    capacity: int = 2
    ttl_seconds: float = 1800
    reap_interval: float = 5
    access_token: str | None = None
    max_body_bytes: int = 51 * 1024 * 1024

    def __post_init__(self):
        origin = urlsplit(self.origin)
        if (
            origin.scheme not in {"http", "https"}
            or not origin.netloc
            or origin.path
            or origin.query
            or origin.fragment
            or origin.username is not None
            or (
                origin.scheme == "http" and origin.hostname not in {"127.0.0.1", "localhost", "::1"}
            )
        ):
            raise ValueError("Origin must be an exact HTTPS origin or loopback HTTP origin")
        if (
            not 1 <= self.capacity <= 8
            or not all(math.isfinite(v) and v > 0 for v in (self.ttl_seconds, self.reap_interval))
            or self.ttl_seconds > 86400
            or self.max_body_bytes <= 0
        ):
            raise ValueError("Invalid controller capacity, lifetime or body limit")
        if self.access_token is not None and len(self.access_token) < 32:
            raise ValueError("Controller access token must have at least 32 characters")
        state = self.state_dir.expanduser().resolve()
        if state == state.parent or state == Path.home().resolve() or state.is_relative_to(ROOT):
            raise ValueError("Use a dedicated private state directory outside the checkout")

    @classmethod
    def from_environment(cls):
        return cls(
            state_dir=Path(os.environ.get("MLS_CONTROLLER_STATE", str(cls.state_dir))),
            origin=os.environ.get("MLS_CONTROLLER_ORIGIN", cls.origin),
            capacity=int(os.environ.get("MLS_CONTROLLER_CAPACITY", "2")),
            ttl_seconds=float(os.environ.get("MLS_CONTROLLER_TTL_SECONDS", "1800")),
            reap_interval=float(os.environ.get("MLS_CONTROLLER_REAP_SECONDS", "5")),
            access_token=os.environ.get("MLS_CONTROLLER_ACCESS_TOKEN"),
        )


class CapacityFull(Exception):
    pass


def checksum(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Store:
    def __init__(self, settings):
        self.settings = settings
        self.root = settings.state_dir.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix" and self.root.stat().st_mode & 0o077:
            raise ValueError("Controller state directory must be private (chmod 700)")
        self.lease = None
        self.connection = None
        try:
            descriptor = os.open(self.root / "controller.lock", os.O_CREAT | os.O_RDWR, 0o600)
            self.lease = os.fdopen(descriptor, "a+b")
            self.lease.write(b"0")
            self.lease.flush()
            self.lease.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            token_path = self.root / "access-token"
            if settings.access_token:
                self.access_token = settings.access_token
            else:
                if not token_path.exists():
                    fd = os.open(token_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(fd, "w") as stream:
                        stream.write(secrets.token_urlsafe(32))
                self.access_token = token_path.read_text().strip()
                if len(self.access_token) < 32:
                    raise ValueError("Invalid private controller token file")
            self.guard = threading.RLock()
            self.connection = sqlite3.connect(
                self.root / "controller.sqlite3", check_same_thread=False, isolation_level=None
            )
            self.connection.row_factory = sqlite3.Row
            self.connection.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL,
                    project TEXT UNIQUE NOT NULL, port INTEGER NOT NULL,
                    status TEXT NOT NULL
                        CHECK(status IN ('starting','ready','stopping','terminated')),
                    expires REAL NOT NULL, container_id TEXT, reason TEXT
                );
                -- Do not reuse an old endpoint for another visitor while an old
                -- HTTP request might still be in flight. These are ledger entries,
                -- not open sockets or live capacity reservations.
                CREATE UNIQUE INDEX IF NOT EXISTS assigned_port ON sessions(port);
            """)
            self.connection.execute(
                "INSERT OR IGNORE INTO metadata VALUES('owner', ?)", (uuid4().hex[:12],)
            )
            self.owner = self.connection.execute(
                "SELECT value FROM metadata WHERE key='owner'"
            ).fetchone()[0]
        except BaseException:
            self.close()
            raise

    def create(self, port):
        with self.guard:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                count = self.connection.execute(
                    "SELECT count(*) FROM sessions WHERE status!='terminated'"
                ).fetchone()[0]
                if count >= self.settings.capacity:
                    raise CapacityFull()
                sid, token = uuid4().hex, secrets.token_urlsafe(32)
                self.connection.execute(
                    "INSERT INTO sessions VALUES(?,?,?,?,?,?,NULL,NULL)",
                    (
                        sid,
                        checksum(token),
                        f"mlsrt-{self.owner}-{sid}",
                        port,
                        "starting",
                        time.time() + self.settings.ttl_seconds,
                    ),
                )
                self.connection.execute("COMMIT")
                return self.get(sid), token
            except BaseException:
                self.connection.execute("ROLLBACK")
                raise

    def get(self, sid):
        with self.guard:
            row = self.connection.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            return dict(row) if row else None

    def authorize(self, token, sid=None):
        if not token or len(token) > 128:
            return None
        with self.guard:
            row = self.connection.execute(
                "SELECT * FROM sessions WHERE token_hash=?", (checksum(token),)
            ).fetchone()
            return dict(row) if row and (sid is None or row["id"] == sid) else None

    def active(self):
        with self.guard:
            return [
                dict(r)
                for r in self.connection.execute(
                    "SELECT * FROM sessions WHERE status!='terminated'"
                )
            ]

    def ready(self, sid, container_id):
        with self.guard:
            self.connection.execute(
                "UPDATE sessions SET status='ready',container_id=? "
                "WHERE id=? AND status='starting'",
                (container_id, sid),
            )

    def stop(self, sid, reason):
        with self.guard:
            self.connection.execute(
                "UPDATE sessions SET status='stopping',reason=coalesce(reason,?) "
                "WHERE id=? AND status!='terminated'",
                (reason, sid),
            )

    def terminated(self, sid):
        with self.guard:
            self.connection.execute("UPDATE sessions SET status='terminated' WHERE id=?", (sid,))

    def close(self):
        if self.connection:
            self.connection.close()
        if self.lease:
            self.lease.close()
