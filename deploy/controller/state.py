"""Private controller registry, independent of every ML Studio application DB."""

import hashlib
import hmac
import json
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

    infrastructure_token: str | None = None
    idle_grace_seconds: int = 300
    boot_grace_seconds: int = 600
    launch_hold_seconds: int = 120
    reservation_cooldown_seconds: int = 900

    presence_seconds: int = 180
    proxy_secret: str | None = None
    public: bool = False
    creation_limit: int = 2
    creation_window: int = 600
    global_creation_limit: int = 6
    request_limit: int = 240
    training_attempts: int = 5
    public_body_bytes: int = 65536
    public_workspace_bytes: int = 256 * 1024**2
    public_backend_memory: int = 2 * 1024**3
    public_frontend_memory: int = 512 * 1024**2
    public_proxy_memory: int = 128 * 1024**2
    public_backend_cpus: float = 1
    public_frontend_cpus: float = 0.5
    public_proxy_cpus: float = 0.25
    public_pids: int = 128
    public_run_seconds: int = 90

    def __post_init__(self):
        if self.public and self.ttl_seconds > 1800:
            raise ValueError("Public sessions cannot exceed 1800 seconds")
        if self.proxy_secret is not None and len(self.proxy_secret) < 32:
            raise ValueError("Proxy secret must contain at least 32 characters")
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
        if (
            any(
                v < 1
                for v in (
                    self.creation_limit,
                    self.creation_window,
                    self.global_creation_limit,
                    self.request_limit,
                    self.training_attempts,
                )
            )
            or not 1024 <= self.public_body_bytes <= 65536
            or not 64 * 1024**2 <= self.public_workspace_bytes <= self.public_backend_memory // 4
            or not 512 * 1024**2 <= self.public_backend_memory <= 8 * 1024**3
            or not 256 * 1024**2 <= self.public_frontend_memory <= 2 * 1024**3
            or not 64 * 1024**2 <= self.public_proxy_memory <= 512 * 1024**2
            or not 32 <= self.public_pids <= 256
            or not 10 <= self.public_run_seconds <= 120
            or any(
                not math.isfinite(v) or not 0.1 <= v <= 2
                for v in (
                    self.public_backend_cpus,
                    self.public_frontend_cpus,
                    self.public_proxy_cpus,
                )
            )
        ):
            raise ValueError("Invalid public playground limits")
        if self.infrastructure_token is not None and len(self.infrastructure_token) < 32:
            raise ValueError("Infrastructure token must have at least 32 characters")
        if (
            not 1 <= self.idle_grace_seconds <= 3600
            or not 1 <= self.boot_grace_seconds <= 3600
            or not 1 <= self.launch_hold_seconds <= 300
            or self.reservation_cooldown_seconds
            <= self.launch_hold_seconds + self.idle_grace_seconds
        ):
            raise ValueError("Invalid infrastructure grace periods or reservation cooldown")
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
            proxy_secret=os.environ.get("MLS_CONTROLLER_PROXY_SECRET"),
            infrastructure_token=os.environ.get("MLS_CONTROLLER_INFRA_TOKEN"),
            idle_grace_seconds=int(os.environ.get("MLS_HOST_IDLE_SECONDS", "300")),
            boot_grace_seconds=int(os.environ.get("MLS_HOST_BOOT_GRACE_SECONDS", "600")),
            launch_hold_seconds=int(os.environ.get("MLS_HOST_LAUNCH_HOLD_SECONDS", "120")),
            reservation_cooldown_seconds=int(
                os.environ.get("MLS_HOST_RESERVATION_COOLDOWN_SECONDS", "900")
            ),
            public=os.environ.get("MLS_CONTROLLER_PUBLIC", "0") == "1",
            **{
                name: conversion(os.environ["MLS_PUBLIC_" + name.removeprefix("public_").upper()])
                for name, conversion in {
                    "creation_limit": int,
                    "creation_window": int,
                    "global_creation_limit": int,
                    "request_limit": int,
                    "training_attempts": int,
                    "public_body_bytes": int,
                    "public_workspace_bytes": int,
                    "public_backend_memory": int,
                    "public_frontend_memory": int,
                    "public_proxy_memory": int,
                    "public_backend_cpus": float,
                    "public_frontend_cpus": float,
                    "public_proxy_cpus": float,
                    "public_pids": int,
                    "public_run_seconds": int,
                }.items()
                if "MLS_PUBLIC_" + name.removeprefix("public_").upper() in os.environ
            },
        )


class AdmissionClosed(Exception):
    pass


class RateLimited(Exception):
    pass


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
            columns = {r[1] for r in self.connection.execute("PRAGMA table_info(sessions)")}
            for name, declaration in (
                ("public", "INTEGER NOT NULL DEFAULT 0"),
                ("slot", "INTEGER"),
                ("last_seen_at", "REAL"),
            ):
                if name not in columns:
                    self.connection.execute(f"ALTER TABLE sessions ADD COLUMN {name} {declaration}")
            self.connection.executescript("""
                CREATE UNIQUE INDEX IF NOT EXISTS active_slot ON sessions(slot)
                    WHERE status!='terminated' AND slot IS NOT NULL;
                CREATE TABLE IF NOT EXISTS limits (
                    key TEXT PRIMARY KEY, count INTEGER NOT NULL, until REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (
                    session_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    PRIMARY KEY(session_id, request_id)
                );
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

    def client_key(self, address):
        # Store only keyed digests, never raw client addresses. No forwarded
        # headers are trusted: deployments behind a proxy share its allowance.
        return hmac.new(self.access_token.encode(), address.encode(), "sha256").hexdigest()

    def _limit(self, key, maximum, seconds):
        now = time.time()
        self.connection.execute("DELETE FROM limits WHERE until<=?", (now,))
        row = self.connection.execute("SELECT count FROM limits WHERE key=?", (key,)).fetchone()
        if row and row[0] >= maximum:
            raise RateLimited()
        self.connection.execute(
            "INSERT INTO limits VALUES(?,1,?) ON CONFLICT(key) DO UPDATE SET count=count+1",
            (key, now + seconds),
        )

    def limit(self, key, maximum, seconds=60):
        with self.guard:
            self._limit(key, maximum, seconds)

    def training_attempt(self, sid, request_id):
        with self.guard:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                if self.connection.execute(
                    "SELECT 1 FROM attempts WHERE session_id=? AND request_id=?", (sid, request_id)
                ).fetchone():
                    self.connection.execute("COMMIT")
                    return
                count = self.connection.execute(
                    "SELECT count(*) FROM attempts WHERE session_id=?", (sid,)
                ).fetchone()[0]
                if count >= self.settings.training_attempts:
                    raise RateLimited()
                self.connection.execute("INSERT INTO attempts VALUES(?,?)", (sid, request_id))
                self.connection.execute("COMMIT")
            except BaseException:
                self.connection.execute("ROLLBACK")
                raise

    def create(self, port, client_key=None):
        with self.guard:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                gate = self.connection.execute(
                    "SELECT value FROM metadata WHERE key='infrastructure'"
                ).fetchone()
                if gate and json.loads(gate[0]).get("draining"):
                    raise AdmissionClosed()
                if self.settings.public:
                    if client_key is None:
                        raise ValueError("Public admission requires a client key")
                    self._limit("attempt:" + client_key, 10, 60)
                    self._limit("attempt:global", 30, 60)
                count = self.connection.execute(
                    "SELECT count(*) FROM sessions WHERE status!='terminated'"
                ).fetchone()[0]
                if count >= self.settings.capacity:
                    # Attempts are charged independently of successful allocation.
                    self.connection.execute("COMMIT")
                    raise CapacityFull()
                if self.settings.public:
                    self._limit(
                        "create:" + client_key,
                        self.settings.creation_limit,
                        self.settings.creation_window,
                    )
                    self._limit("create:global", self.settings.global_creation_limit, 60)
                if gate:
                    protection = json.loads(gate[0])
                    protection.update(reserved_until=0, idle_since=None, reservation_used=True)
                    self.connection.execute(
                        "UPDATE metadata SET value=? WHERE key='infrastructure'",
                        (json.dumps(protection),),
                    )
                used = {
                    r[0]
                    for r in self.connection.execute(
                        "SELECT slot FROM sessions WHERE status!='terminated' AND slot IS NOT NULL"
                    )
                }
                slot = next(n for n in range(8) if n not in used) if self.settings.public else None
                sid, token = uuid4().hex, secrets.token_urlsafe(32)
                self.connection.execute(
                    "INSERT INTO sessions(id,token_hash,project,port,status,expires,public,slot) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        sid,
                        checksum(token),
                        f"mlsrt-{self.owner}-{sid}",
                        port,
                        "starting",
                        time.time() + self.settings.ttl_seconds,
                        int(self.settings.public),
                        slot,
                    ),
                )
                self.connection.execute("COMMIT")
                return self.get(sid), token
            except BaseException:
                if self.connection.in_transaction:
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
                "UPDATE sessions SET status='ready',container_id=?,last_seen_at=? "
                "WHERE id=? AND status='starting'",
                (container_id, time.time(), sid),
            )

    def heartbeat(self, sid):
        with self.guard:
            row = self.get(sid)
            if (
                not row
                or not row["public"]
                or row["status"] != "ready"
                or row["expires"] <= time.time()
            ):
                return False
            if row["last_seen_at"] is None or time.time() - row["last_seen_at"] >= 5:
                self.connection.execute(
                    "UPDATE sessions SET last_seen_at=? WHERE id=?", (time.time(), sid)
                )
            return True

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
