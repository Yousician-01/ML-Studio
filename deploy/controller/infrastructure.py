"""Optional host lifecycle gate; never changes product databases or Run state."""

import json
import time
from pathlib import Path


def boot_identifier():
    # Unlike process lifetime, this survives controller restart and changes on
    # an EC2 stop/start. AWS setup intentionally uses ordinary boots, not hibernate.
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


class Infrastructure:
    def __init__(self, manager, *, boot_id=None, clock=time.monotonic):
        self.manager = manager
        self.store = manager.store
        self.settings = manager.settings
        self.clock = clock
        boot = boot_id or boot_identifier()
        with self.store.guard:
            state = self._load()
            if state.get("boot_id") != boot:
                self._save(
                    {
                        "boot_id": boot,
                        "draining": False,
                        "idle_since": None,
                        "reserved_until": 0,
                        "next_reservation": 0,
                    }
                )

    def _load(self):
        row = self.store.connection.execute(
            "SELECT value FROM metadata WHERE key='infrastructure'"
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def _save(self, state):
        self.store.connection.execute(
            "INSERT INTO metadata VALUES('infrastructure',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(state),),
        )

    def draining(self):
        with self.store.guard:
            return bool(self._load()["draining"])

    def reserve(self):
        # No extension for repeated start requests. Status polling never calls
        # this method. The cooldown exceeds hold+idle grace by default.
        with self.store.guard:
            state = self._load()
            now = self.clock()
            active = self.store.connection.execute(
                "SELECT 1 FROM sessions WHERE status!='terminated' LIMIT 1"
            ).fetchone()
            if (
                not state["draining"]
                and not active
                and (now >= state["next_reservation"] or state.get("reservation_used", False))
            ):
                state.update(
                    reservation_used=False,
                    reserved_until=now + self.settings.launch_hold_seconds,
                    next_reservation=now + self.settings.reservation_cooldown_seconds,
                )
                self._save(state)
            return not state["draining"]

    def claim_idle(self):
        # jobs covers the short interval between terminal DB state and worker
        # completion. Nonterminal sessions cover training/provision/cleanup.
        with self.manager.guard, self.store.guard:
            self.store.connection.execute("BEGIN IMMEDIATE")
            try:
                state = self._load()
                now = self.clock()
                active = self.store.connection.execute(
                    "SELECT 1 FROM sessions WHERE status!='terminated' LIMIT 1"
                ).fetchone()
                if not state["draining"]:
                    if active or self.manager.jobs or self.manager.leases:
                        state["idle_since"] = None
                    elif state["idle_since"] is None:
                        state["idle_since"] = now
                    elif (
                        now - state["idle_since"] >= self.settings.idle_grace_seconds
                        and now >= self.settings.boot_grace_seconds
                        and now >= state["reserved_until"]
                    ):
                        state["draining"] = True
                self._save(state)
                self.store.connection.execute("COMMIT")
                return state["draining"]
            except BaseException:
                self.store.connection.execute("ROLLBACK")
                raise
