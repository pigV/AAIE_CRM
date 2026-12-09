"""File handoff from the protected CRM page to the official tuition worker."""
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4
import fcntl
import json
import os
import tempfile


def request_year(value):
    value = str(value)
    if len(value) != 4 or not value.isascii() or not value.isdecimal() or not 2000 <= int(value) <= 2099:
        raise ValueError("请选择有效的学费年度。")
    return int(value)


def pending_directory(root):
    return root / "k12-tuition-requests" / "pending"


def _paths(root, school, year):
    if type(school) is not int or school < 1:
        raise ValueError("请选择学校。")
    directory = pending_directory(root)
    name = f"{school}-{request_year(year)}.json"
    return directory / name, directory.parent / "results" / name


def _publish(path, data, *, replace):
    base = path.parent.parent
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=".tuition-", dir=base)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            try:
                os.link(temporary, path)
            except FileExistsError:
                pass
    finally:
        Path(temporary).unlink(missing_ok=True)


def enqueue(root, school, year, actor):
    pending, _ = _paths(root, school, year)
    _publish(pending, {"school_id": school, "year": year, "actor": actor, "request_id": uuid4().hex},
             replace=False)


def latest(root, school, year):
    pending, completed = _paths(root, school, year)
    try:
        wait = json.loads(pending.read_text(encoding="utf-8"))
    except FileNotFoundError:
        wait = None
    try:
        value = json.loads(completed.read_text(encoding="utf-8"))
    except FileNotFoundError:
        value = None
    if wait and (not value or wait["request_id"] != value["request_id"]):
        return {"status": "pending"}
    return value


@contextmanager
def processing(root):
    directory = pending_directory(root)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory.parent / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield sorted(directory.glob("*.json"))


def complete(root, path, request, result):
    pending, completed = _paths(root, request["school_id"], request["year"])
    if pending != path:
        raise ValueError("Invalid school tuition request path")
    _publish(completed, {**result, "request_id": request["request_id"]}, replace=True)
    pending.unlink()
