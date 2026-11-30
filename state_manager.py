"""Persistent JSON state management and single-instance process lock."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@dataclass
class ClaimerState:
    script_status: str = "idle"
    total_attempt_count: int = 0
    successful_attempt_count: int = 0
    last_attempt_timestamp: str | None = None
    last_error: str | None = None
    current_config_index: int = 0
    current_ad_index: int = 0
    current_fd_index: int = 0
    created_instance_ocid: str | None = None
    instance_lifecycle_state: str | None = None
    last_successful_configuration: dict[str, Any] | None = None
    should_stop: bool = False
    pending_launch: dict[str, Any] | None = None
    last_known_ips: dict[str, str | None] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClaimerState:
        defaults = asdict(cls())
        for key in defaults:
            if key in data:
                defaults[key] = data[key]
        return cls(**defaults)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ProcessLockError(RuntimeError):
    """Raised when another instance of the claimer is already running."""


class ProcessLock:
    """OS-level advisory file lock preventing concurrent claimer runs."""

    def __init__(self, lock_path: str | Path = "state/claimer.lock") -> None:
        self.lock_path = Path(lock_path)
        self._fh: Any = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        try:
            fh.seek(0)
            if os.name == "nt":
                # Ensure file has at least 1 byte for byte-range locking on Windows
                content = fh.read()
                if not content:
                    fh.write(" ")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise ProcessLockError(
                f"Another claimer process appears to be running (lock held at {self.lock_path})."
            ) from exc

        # Write current PID metadata after lock is acquired
        fh.seek(0)
        fh.truncate()
        fh.write(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "started_at": datetime.now(timezone.utc).isoformat(),
                }
            )
        )
        fh.flush()
        self._fh = fh

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> ProcessLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class StateManager:
    """Manages atomic reads and writes for state/state.json."""

    def __init__(self, state_path: str | Path = "state/state.json") -> None:
        self.state_path = Path(state_path)

    def load(self) -> ClaimerState:
        if not self.state_path.exists():
            return ClaimerState()
        with self.state_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return ClaimerState()
        return ClaimerState.from_dict(raw)

    def save(self, state: ClaimerState) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state.to_dict(), indent=2)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.state_path.parent),
            prefix=".state_",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_fh:
                tmp_fh.write(payload)
                tmp_fh.flush()
                os.fsync(tmp_fh.fileno())
            os.replace(tmp_name, self.state_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
            raise
