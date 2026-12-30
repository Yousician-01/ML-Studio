"""Bounded lifecycle jobs; access is revoked before asynchronous teardown."""

import logging
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from deploy.controller.runtime import ComposeRuntime
from deploy.controller.state import Store

LOG = logging.getLogger(__name__)


class PresenceChecking(RuntimeError):
    pass


class Manager:
    def __init__(self, settings, runtime=None):
        self.settings = settings
        self.store = Store(settings)
        try:
            self.runtime = (
                runtime if runtime is not None else ComposeRuntime(self.store.owner, settings)
            )
        except BaseException:
            self.store.close()
            raise
        self.jobs = set()
        self.guard = threading.RLock()
        self.leases = {}
        self.bindings = {}
        self.absence_checks = {}
        self.presence_checking = set()
        self.stopping = threading.Event()
        self.pool = ThreadPoolExecutor(
            max_workers=settings.capacity + 1, thread_name_prefix="mls-runtime"
        )
        self.infrastructure = None
        if settings.infrastructure_token:
            from deploy.controller.infrastructure import Infrastructure

            try:
                self.infrastructure = Infrastructure(self)
            except BaseException:
                self.pool.shutdown(wait=True)
                self.store.close()
                raise
        # A previous controller's in-flight start may have partially created a
        # stack. Never relaunch it or assume its data/resources were removed.
        for row in self.store.active():
            self.store.stop(row["id"], "controller_restarted")
        self.sweep()
        self.reaper = threading.Thread(target=self._reap, name="mls-expiration", daemon=False)
        self.reaper.start()

    def create(self, client_key=None):
        if self.stopping.is_set():
            raise RuntimeError("Controller is shutting down")
        for _ in range(8):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            try:
                row, token = self.store.create(port, client_key)
            except sqlite3.IntegrityError:
                continue
            self.schedule(row["id"], "start")
            return row, token
        raise RuntimeError("Cannot reserve an instance endpoint")

    def schedule(self, sid, action):
        with self.guard:
            if sid in self.jobs:
                return
            self.jobs.add(sid)
            try:
                self.pool.submit(self._job, sid, action)
            except BaseException:
                self.jobs.discard(sid)
                raise

    def _cleanup(self, sid):
        # Revocation precedes cleanup. The reaper retries once every in-flight
        # request has closed its own sockets and returned its lease.
        with self.guard:
            if self.leases.get(sid, 0):
                return
        try:
            self.runtime.stop(self.store.get(sid))
            self.store.terminated(sid)
            with self.guard:
                self.bindings.pop(sid, None)
        except Exception as error:
            # Keep status/capacity occupied and retry; never claim deletion when
            # Docker is unavailable. Do not expose Docker stderr or credentials.
            LOG.warning("Runtime cleanup pending (%s)", type(error).__name__)

    def _job(self, sid, action):
        try:
            row = self.store.get(sid)
            if action == "start" and row["status"] == "starting":
                cid = self.runtime.start(row)
                if row["expires"] <= time.time():
                    self.store.stop(sid, "expired")
                if row.get("public"):
                    endpoint = self.runtime.resolve({**row, "container_id": cid})
                    with self.guard:
                        self.bindings[sid] = endpoint
                self.store.ready(sid, cid)
            elif action == "check" and row["status"] == "ready":
                self.check_presence(row)
                if self.store.get(sid)["status"] != "ready":
                    return
                try:
                    self.resolve(row)
                except (OSError, RuntimeError, ValueError):
                    self.store.stop(sid, "runtime_unavailable")
        except Exception as error:
            LOG.warning("Runtime operation failed (%s)", type(error).__name__)
            self.store.stop(sid, "startup_failed")
        finally:
            try:
                if self.store.get(sid)["status"] == "stopping":
                    self._cleanup(sid)
            finally:
                with self.guard:
                    self.jobs.discard(sid)

    def live(self, sid):
        row = self.store.get(sid)
        return bool(row and row["status"] == "ready" and row["expires"] > time.time())

    def acquire(self, sid):
        with self.guard:
            if sid in self.presence_checking:
                raise PresenceChecking("Checking presence")
            if not self.live(sid):
                raise RuntimeError("Runtime access revoked")
            self.leases[sid] = self.leases.get(sid, 0) + 1

    def release(self, sid):
        with self.guard:
            count = self.leases.get(sid, 0)
            if count <= 1:
                self.leases.pop(sid, None)
            else:
                self.leases[sid] = count - 1

    def resolve(self, row):
        self.acquire(row["id"])
        try:
            endpoint = self.runtime.resolve(row)
            with self.guard:
                if not self.live(row["id"]):
                    raise RuntimeError("Runtime access revoked")
                previous = self.bindings.setdefault(row["id"], endpoint)
                if previous != endpoint:
                    self.store.stop(row["id"], "runtime_changed")
                    raise RuntimeError("Runtime incarnation changed")
            return endpoint
        finally:
            self.release(row["id"])

    def stop(self, sid, reason="terminated_by_owner"):
        self.store.stop(sid, reason)
        self.schedule(sid, "stop")

    def check_presence(self, row):
        if not row.get("public") or row["status"] != "ready":
            return
        seen = row.get("last_seen_at")
        if seen is None or time.time() - seen < self.settings.presence_seconds:
            self.absence_checks.pop(row["id"], None)
            return
        # Admission holds a routing lease through the upstream response. Close
        # the check/admission race under the same guard used by acquire().
        with self.guard:
            if self.leases.get(row["id"]):
                return
            self.presence_checking.add(row["id"])
        try:
            began = self.absence_checks.setdefault(row["id"], time.monotonic())
            try:
                busy = self.runtime.training_active(row)
            except (OSError, RuntimeError, ValueError):
                busy = time.monotonic() - began < self.settings.public_run_seconds + 30
            busy = busy and time.monotonic() - began < self.settings.public_run_seconds + 30
            with self.guard, self.store.guard:
                fresh = self.store.get(row["id"])
                if (
                    not busy
                    and fresh["status"] == "ready"
                    and time.time() - fresh["last_seen_at"] >= self.settings.presence_seconds
                ):
                    self.store.stop(row["id"], "browser_abandoned")
        finally:
            with self.guard:
                self.presence_checking.discard(row["id"])

    def sweep(self):
        for row in self.store.active():
            if row["expires"] <= time.time():
                self.store.stop(row["id"], "expired")
                row = self.store.get(row["id"])
            if row["status"] == "stopping":
                self.schedule(row["id"], "stop")
            elif row["status"] == "ready":
                self.schedule(row["id"], "check")

    def _reap(self):
        while not self.stopping.wait(self.settings.reap_interval):
            try:
                self.sweep()
            except Exception as error:
                LOG.warning("Runtime reconciliation deferred (%s)", type(error).__name__)

    def close(self):
        self.stopping.set()
        self.reaper.join()
        for row in self.store.active():
            self.stop(row["id"], "controller_shutdown")
        self.pool.shutdown(wait=True)
        # Cover a stop arriving between a job's final check and job removal.
        for row in self.store.active():
            self._cleanup(row["id"])
        self.store.close()
