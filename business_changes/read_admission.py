"""Protect the single expensive snapshot reader under concurrent refresh."""
from concurrent.futures import Future, TimeoutError
from functools import wraps
from threading import BoundedSemaphore, Lock

_snapshot_slots = BoundedSemaphore(1)
_dashboard_waiters = BoundedSemaphore(3)
_DASHBOARD_WAIT_SECONDS = 5
_dashboard_entries = {}
_dashboard_entry_lock = Lock()
_dashboard_entry_followers = BoundedSemaphore(3)


class SnapshotBusy(RuntimeError):
    pass


def snapshot_busy(handler):
    return handler.json_response(
        {"ok": False, "code": "snapshot_busy", "retry_after_seconds": 2}, 503
    )


def read_dashboard_entry(handler, key, load):
    """Share only in-flight, equally authorized initial loads for one session."""
    with _dashboard_entry_lock:
        flight = _dashboard_entries.get(key)
        owner = flight is None
        if owner:
            if len(_dashboard_entries) >= 4:
                raise SnapshotBusy
            flight = Future()
            _dashboard_entries[key] = flight

    if not owner:
        if not _dashboard_entry_followers.acquire(blocking=False):
            raise SnapshotBusy
        try:
            try:
                packet = flight.result(timeout=10)
            except TimeoutError:
                raise SnapshotBusy from None
            if packet is None:
                raise SnapshotBusy
            return packet
        finally:
            _dashboard_entry_followers.release()

    packet = None
    try:
        if not _acquire_snapshot_slot(handler):
            raise SnapshotBusy
        try:
            packet = load()
        finally:
            _snapshot_slots.release()
        return packet
    finally:
        with _dashboard_entry_lock:
            _dashboard_entries.pop(key)
        flight.set_result(packet)


def _acquire_snapshot_slot(handler):
    if _snapshot_slots.acquire(blocking=False):
        return True
    query = getattr(handler, "query", {})
    if query.get("surface") != ["dashboard_overview"] or query.get("dashboard_wait") != ["1"]:
        return False
    # Some browsers cannot use origin-wide Web Locks on a LAN HTTP address.
    # Admit a short, bounded wait for their dashboard reads; the render cap stays at one.
    if not _dashboard_waiters.acquire(blocking=False):
        return False
    try:
        return _snapshot_slots.acquire(timeout=_DASHBOARD_WAIT_SECONDS)
    finally:
        _dashboard_waiters.release()


def limit_snapshot_reads(function):
    @wraps(function)
    def wrapped(handler, method):
        if method != "GET" or not getattr(handler, "user", None):
            return function(handler, method)
        if not _acquire_snapshot_slot(handler):
            return snapshot_busy(handler)
        try:
            return function(handler, method)
        finally:
            _snapshot_slots.release()
    return wrapped
