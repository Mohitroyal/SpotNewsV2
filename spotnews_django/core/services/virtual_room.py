import json
import os
import threading
import time
from typing import Callable, Optional, Tuple

try:
    import fcntl
except ImportError:  # Windows local dev/testing fallback
    fcntl = None


class PeakVirtualRoom:
    """
    Cross-worker (Linux fcntl.flock) + per-process peak-time Virtual Waiting Room
    with fair per-user rate-limiting.

    - Off-peak (active < capacity and empty queue): admits immediately with 0 wait.
    - Peak traffic (e.g., 7th+ concurrent user when capacity=6 is full): never rejects;
      places excess requests into a fair FIFO virtual waiting room and admits them
      as active slots complete.
    """

    def __init__(
        self,
        capacity: Optional[int] = None,
        state_path: Optional[str] = None,
        lease_ttl_sec: float = 210.0,
    ):
        self.capacity = max(1, int(capacity or os.getenv("VIRTUAL_ROOM_CAPACITY", "6")))
        self.state_path = state_path or os.getenv(
            "VIRTUAL_ROOM_STATE_PATH",
            os.path.join(os.getenv("TMPDIR", "/tmp"), "spotnews_virtual_room_v1.json"),
        )
        self.lock_path = f"{self.state_path}.lock"
        self.lease_ttl_sec = float(lease_ttl_sec)
        self._proc_lock = threading.Lock()
        self._mem_state = self._default_state()

    @staticmethod
    def _default_state() -> dict:
        return {
            "seq": 0,
            "active": {},      # ticket_id -> {user_key, pid, started_at, heartbeat_at}
            "queue": [],       # [{ticket_id, user_key, pid, seq, user_depth, created_at, heartbeat_at}]
            "avg_sec": 3.5,    # exponential moving average render duration
        }

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        if not pid or pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if os.name == "nt":
            return True
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except Exception:
            return True

    def _prune_stale_locked(self, state: dict, now: float) -> None:
        cutoff = now - self.lease_ttl_sec
        active = state.get("active") or {}
        dead_active = [
            tid for tid, info in active.items()
            if float(info.get("heartbeat_at", 0)) < cutoff or not self._is_pid_alive(int(info.get("pid", 0)))
        ]
        for tid in dead_active:
            active.pop(tid, None)
        state["active"] = active

        queue = state.get("queue") or []
        state["queue"] = [
            q for q in queue
            if float(q.get("heartbeat_at", 0)) >= cutoff and self._is_pid_alive(int(q.get("pid", 0)))
        ]

    def _with_shared_state(self, mutator: Callable[[dict, float], Tuple]):
        now = time.time()
        with self._proc_lock:
            if fcntl is None:
                self._prune_stale_locked(self._mem_state, now)
                return mutator(self._mem_state, now)

            lock_dir = os.path.dirname(self.lock_path)
            if lock_dir:
                os.makedirs(lock_dir, exist_ok=True)
            with open(self.lock_path, "a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    state = None
                    if os.path.exists(self.state_path):
                        try:
                            with open(self.state_path, "r", encoding="utf-8") as sf:
                                state = json.load(sf)
                        except Exception:
                            state = None
                    if not isinstance(state, dict):
                        state = self._default_state()

                    self._prune_stale_locked(state, now)
                    result = mutator(state, now)

                    tmp_path = f"{self.state_path}.{os.getpid()}.tmp"
                    with open(tmp_path, "w", encoding="utf-8") as wf:
                        json.dump(state, wf)
                    os.replace(tmp_path, self.state_path)
                    return result
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _sort_queue_locked(state: dict) -> None:
        state["queue"].sort(key=lambda item: (int(item.get("user_depth", 0)), int(item.get("seq", 0))))

    def snapshot(self) -> dict:
        def _op(state: dict, now: float):
            return (
                {
                    "capacity": self.capacity,
                    "active_count": len(state["active"]),
                    "queue_length": len(state["queue"]),
                    "is_peak": len(state["active"]) >= self.capacity or len(state["queue"]) > 0,
                    "avg_sec": round(float(state.get("avg_sec", 3.5)), 2),
                },
            )
        return self._with_shared_state(_op)[0]

    def enqueue_or_admit(self, ticket_id: str, user_key: str) -> Tuple[bool, int, int]:
        """
        Register a generation ticket.
        Returns (admitted_immediately, queue_position_1based_or_0, estimated_wait_sec).
        """
        ukey = str(user_key or "anon").strip() or "anon"

        def _op(state: dict, now: float):
            active = state["active"]
            queue = state["queue"]

            if ticket_id in active:
                active[ticket_id]["heartbeat_at"] = now
                return (True, 0, 0)

            for idx, q in enumerate(queue):
                if q["ticket_id"] == ticket_id:
                    q["heartbeat_at"] = now
                    avg = float(state.get("avg_sec", 3.5))
                    return (False, idx + 1, max(2, int(round(((idx + 1) / self.capacity) * avg + avg))))

            # Off-peak fast path: capacity available and nobody waiting ahead
            if len(active) < self.capacity and len(queue) == 0:
                active[ticket_id] = {
                    "user_key": ukey,
                    "pid": os.getpid(),
                    "started_at": now,
                    "heartbeat_at": now,
                }
                return (True, 0, 0)

            # Peak-time Virtual Waiting Room with per-user fair depth
            state["seq"] = int(state.get("seq", 0)) + 1
            user_depth = sum(1 for a in active.values() if a.get("user_key") == ukey) + sum(
                1 for q in queue if q.get("user_key") == ukey
            )
            queue.append({
                "ticket_id": ticket_id,
                "user_key": ukey,
                "pid": os.getpid(),
                "seq": state["seq"],
                "user_depth": user_depth,
                "created_at": now,
                "heartbeat_at": now,
            })
            self._sort_queue_locked(state)

            pos = next((i + 1 for i, q in enumerate(queue) if q["ticket_id"] == ticket_id), len(queue))
            avg = float(state.get("avg_sec", 3.5))
            est_sec = max(2, int(round(((pos - 1) / self.capacity) * avg + avg)))
            return (False, pos, est_sec)

        return self._with_shared_state(_op)

    def try_promote(self, ticket_id: str, can_run_locally: bool = True) -> Tuple[bool, int, int]:
        """
        Heartbeat and promote ticket_id from queue -> active when at front (or within open slots)
        and local worker semaphore permits.
        """
        def _op(state: dict, now: float):
            active = state["active"]
            queue = state["queue"]

            if ticket_id in active:
                active[ticket_id]["heartbeat_at"] = now
                return (True, 0, 0)

            idx = next((i for i, q in enumerate(queue) if q["ticket_id"] == ticket_id), None)
            if idx is None:
                # Ticket missing (pruned or direct worker call) -> admit if room
                if can_run_locally and len(active) < self.capacity:
                    active[ticket_id] = {
                        "user_key": "anon",
                        "pid": os.getpid(),
                        "started_at": now,
                        "heartbeat_at": now,
                    }
                    return (True, 0, 0)
                return (False, 1, 3)

            queue[idx]["heartbeat_at"] = now
            open_slots = self.capacity - len(active)
            # Admit strictly in queue order: only items in the top `open_slots` can step in now
            if can_run_locally and open_slots > 0 and idx < open_slots:
                entry = queue.pop(idx)
                active[ticket_id] = {
                    "user_key": entry.get("user_key", "anon"),
                    "pid": os.getpid(),
                    "started_at": now,
                    "heartbeat_at": now,
                }
                return (True, 0, 0)

            avg = float(state.get("avg_sec", 3.5))
            pos = idx + 1
            est_sec = max(2, int(round(((pos - 1) / self.capacity) * avg + avg)))
            return (False, pos, est_sec)

        return self._with_shared_state(_op)

    def wait_for_slot(
        self,
        ticket_id: str,
        user_key: str,
        local_sem: threading.Semaphore,
        max_wait_sec: float = 210.0,
        poll_sec: float = 0.45,
        on_position_change: Optional[Callable[[int, int], None]] = None,
    ) -> Tuple[bool, bool]:
        """
        Block neatly in the Virtual Waiting Room until both global capacity AND local_sem allow execution.
        Returns (acquired_both, waited_in_virtual_room).
        """
        admitted, pos, est = self.enqueue_or_admit(ticket_id, user_key)
        waited = not admitted
        last_reported_pos = -1
        last_report_ts = 0.0

        if waited and on_position_change:
            last_reported_pos = pos
            last_report_ts = time.monotonic()
            try:
                on_position_change(pos, est)
            except Exception:
                pass

        deadline = time.monotonic() + max_wait_sec
        while True:
            local_ok = local_sem.acquire(blocking=False)
            if admitted:
                if local_ok:
                    return (True, waited)
                # Global slot reserved, wait briefly for local worker semaphore
                if time.monotonic() >= deadline:
                    self.release_ticket(ticket_id)
                    return (False, waited)
                time.sleep(0.25)
                admitted, pos, est = self.try_promote(ticket_id, can_run_locally=False)
                continue

            admitted, pos, est = self.try_promote(ticket_id, can_run_locally=local_ok)
            if admitted:
                if local_ok:
                    return (True, waited)
                # Rare race: promoted without local_ok -> acquire local_sem on next tick
                continue

            if local_ok:
                # Not at front of queue yet; do not hold local_sem while waiting in queue
                try:
                    local_sem.release()
                except Exception:
                    pass

            now_m = time.monotonic()
            if now_m >= deadline:
                self.release_ticket(ticket_id)
                return (False, waited)

            if on_position_change and (pos != last_reported_pos or (now_m - last_report_ts) >= 4.0):
                last_reported_pos = pos
                last_report_ts = now_m
                try:
                    on_position_change(pos, est)
                except Exception:
                    pass

            time.sleep(poll_sec)

    def release_ticket(self, ticket_id: str) -> None:
        def _op(state: dict, now: float):
            info = state["active"].pop(ticket_id, None)
            if info and info.get("started_at"):
                dur = max(0.8, min(45.0, now - float(info["started_at"])))
                prev = float(state.get("avg_sec", 3.5))
                state["avg_sec"] = round(prev * 0.75 + dur * 0.25, 2)
            state["queue"] = [q for q in state["queue"] if q.get("ticket_id") != ticket_id]
            return (True,)

        try:
            self._with_shared_state(_op)
        except Exception:
            pass


virtual_room = PeakVirtualRoom()
