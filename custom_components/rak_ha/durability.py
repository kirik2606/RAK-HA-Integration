"""Private store crash barriers; HA Store remains the envelope writer.

A durable pending marker precedes a write. It is removed only after verified
readback and fsync. Identity anchors survive removal of config entries.
Interrupted writes require recovery; full rollback of all files is not detectable.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import stat


def pending_path(path):
    path = Path(path)
    return path.with_name(path.name + ".pending")


def anchor_path(path):
    path = Path(path)
    return path.with_name(path.name + ".identity")


def read_private(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) & 0o077:
            raise OSError("Unsafe private store file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Private store exceeds limit")
        return data


def strict_json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate store field")
            result[key] = value
        return result

    def constant(_value):
        raise ValueError("Invalid store constant")

    return json.loads(data, object_pairs_hook=pairs, parse_constant=constant)


def sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new(path, data):
    # Exclusive creation; a partial marker deliberately remains on failure.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    sync_dir(Path(path).parent)


def assert_no_pending(path):
    if os.path.lexists(pending_path(path)):
        raise OSError("Interrupted private store write requires recovery")


def read_anchor(path):
    try:
        raw = read_private(anchor_path(path), 128)
    except FileNotFoundError:
        return None
    value = raw.decode("ascii")
    if len(value) != 37 or not value.endswith("\n"):
        raise ValueError("Invalid private store identity")
    return value[:-1]


def ensure_anchor(path, server_id):
    existing = read_anchor(path)
    if existing is None:
        write_new(anchor_path(path), (server_id + "\n").encode("ascii"))
    elif existing != server_id:
        raise ValueError("Private store identity mismatch")


def inspect_store(path, reader):
    assert_no_pending(path)
    data = reader(path)
    anchor = read_anchor(path)
    if anchor is not None and (data is None or data["server_id"] != anchor):
        raise ValueError("Anchored store missing or mismatched")
    return data


def begin_write(path):
    assert_no_pending(path)
    write_new(pending_path(path), b"RAK HA incomplete write; administrator recovery required\n")


def complete_write(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) & 0o077:
            raise OSError("Unsafe private store file")
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_dir(Path(path).parent)
    pending_path(path).unlink()
    sync_dir(Path(path).parent)


async def save_checked(hass, store, data, reader):
    await hass.async_add_executor_job(begin_write, store.path)
    # Any exception or cancellation before completion leaves the marker.
    await store.async_save(deepcopy(data))
    if await hass.async_add_executor_job(reader, store.path) != data:
        raise OSError("Private store write not verified")
    await hass.async_add_executor_job(complete_write, store.path)
