"""Background maintenance for one pool.

MaintenanceWorker runs a periodic check in a background thread:

- poll_locations(auto_repair=True): detect a location going offline or
  coming back, and repair missing copies when one returns.
- backup_metadata(): write the pool database snapshot to each online
  location.
- rebalance(): move copies from fuller to emptier locations.
- probe_location(): measure speed for locations that have no speed value.

Every call is optional. All calls use the engine's thread lock, so they
do not conflict with file operations in other threads.
"""

import threading


class MaintenanceWorker:
    def __init__(
        self,
        store,
        interval=60.0,
        auto_repair=True,
        backup=False,
        rebalance=False,
        probe_unmeasured=False,
        probe_bytes=1024 * 1024,
        on_report=None,
    ):
        if not isinstance(interval, (int, float)) or interval <= 0:
            raise ValueError("interval must be a positive number of seconds")
        self.store = store
        self.interval = float(interval)
        self.auto_repair = bool(auto_repair)
        self.backup = bool(backup)
        self.rebalance = bool(rebalance)
        self.probe_unmeasured = bool(probe_unmeasured)
        self.probe_bytes = int(probe_bytes)
        self.on_report = on_report
        self.last_report = None
        self.errors = []
        self._stop = threading.Event()
        self._thread = None

    @property
    def running(self):
        return self._thread is not None and self._thread.is_alive()

    def run_once(self):
        report = {
            "changes": [],
            "repair": None,
            "backup": [],
            "rebalance": None,
            "probed": {},
        }
        changes = self.store.poll_locations(auto_repair=self.auto_repair)
        report["changes"] = changes
        if self.auto_repair and any(c["online"] for c in changes):
            report["repair"] = self.store.last_repair
        if self.backup:
            report["backup"] = self.store.backup_metadata()
        if self.rebalance:
            report["rebalance"] = self.store.rebalance()
        if self.probe_unmeasured:
            for loc in self.store.list_locations():
                if loc["status"] == "online" and loc["write_mbps"] is None:
                    report["probed"][loc["id"]] = self.store.probe_location(
                        loc["id"], size_bytes=self.probe_bytes
                    )
        self.last_report = report
        if self.on_report is not None:
            self.on_report(report)
        return report

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:  # keep the worker alive after one failure
                self.errors.append(exc)
                if len(self.errors) > 20:
                    del self.errors[:-20]
            if self._stop.wait(self.interval):
                break

    def start(self):
        if self.running:
            return self
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="cpartition-maintenance", daemon=True
        )
        self._thread.start()
        return self

    def stop(self, timeout=5.0):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if not self._thread.is_alive():
                self._thread = None
        return self

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
