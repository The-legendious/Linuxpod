"""
prism.py - show sync progress on iPods running Prism OS.

Prism OS (1.14 and later) is custom iPod firmware that can show
"Syncing N of M", the current song and a progress bar on its
"Do not disconnect." screen. It does this by watching one small file
that the sync app writes: /iPod_Control/Prism/sync-progress, a
512-byte record rewritten in place and fsync'ed after each update.

A Prism OS iPod identifies itself in its SCSI INQUIRY data, which Linux
exposes in sysfs without root: vendor "Prism", revision = OS version.
Any other iPod (Apple firmware, disk mode, a plain folder) gets nothing
extra.

Everything here is optional decoration on top of a sync, so nothing in
this module ever raises: open_progress() returns a reporter whose
methods swallow and log their own errors, and turns itself off after
the first one.
"""

import os
import re
import time

import applog

PROGRESS_PATH = os.path.join("iPod_Control", "Prism", "sync-progress")
RECORD_SIZE = 512
TITLE_LIMIT = 63          # bytes the iPod shows under the count
MIN_VERSION = (1, 14)
MIN_INTERVAL = 1.0        # seconds between writes; each write costs a little sync time

_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")


def _unescape_mount_field(field):
    """/proc/self/mountinfo writes space, tab, newline and backslash as
    \\040, \\011, \\012 and \\134."""
    return _OCTAL_ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), field)


def _block_device_of(mountpoint):
    """The partition (e.g. 'sdb2') mounted at `mountpoint`, or None."""
    mountpoint = os.path.realpath(mountpoint)
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 5 or _unescape_mount_field(parts[4]) != mountpoint:
                    continue
                try:
                    src = _unescape_mount_field(parts[parts.index("-") + 2])
                except (ValueError, IndexError):
                    continue
                if src.startswith("/dev/"):
                    return os.path.basename(os.path.realpath(src))
    except OSError:
        pass
    return None


def _disk_of(partition):
    """'sdb2' -> 'sdb': the whole disk carries the SCSI device info."""
    path = os.path.realpath(f"/sys/class/block/{partition}")
    if os.path.exists(os.path.join(path, "partition")):
        return os.path.basename(os.path.dirname(path))
    return partition


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _parse_version(rev):
    """'1.14' -> (1, 14); anything unreadable -> None."""
    m = re.match(r"\s*(\d+)\.(\d+)", rev or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def prism_info(mountpoint):
    """{'version': (1, 14), 'model': 'iPod Drive'} when the iPod mounted at
    `mountpoint` runs Prism OS with sync-progress support, else None."""
    try:
        part = _block_device_of(mountpoint)
        if not part:
            return None
        dev = f"/sys/class/block/{_disk_of(part)}/device"
        if _read(f"{dev}/vendor") != "Prism":
            return None
        version = _parse_version(_read(f"{dev}/rev"))
        if version is None or version < MIN_VERSION:
            return None
        return {"version": version, "model": _read(f"{dev}/model")}
    except Exception as e:  # detection must never get in a sync's way
        applog.log(f"PRISM: detection failed, treating as a regular iPod: {e!r}")
        return None


def _fit_utf8(text, limit):
    """`text` on one line, at most `limit` bytes, never splitting a character."""
    data = " ".join(str(text).split()).encode("utf-8")
    if len(data) <= limit:
        return data
    return data[:limit].decode("utf-8", "ignore").encode("utf-8")


def build_record(state, done=0, total=0, title=""):
    """The 512-byte progress record."""
    rec = b"PRISMSYNC1\n" + f"state={state}\ndone={int(done)}\ntotal={int(total)}\n".encode("ascii")
    if title:
        rec += b"title=" + _fit_utf8(title, TITLE_LIMIT) + b"\n"
    return rec[:RECORD_SIZE].ljust(RECORD_SIZE, b"\0")


class _NoProgress:
    """Stand-in for iPods that can't show progress: every call does nothing."""

    total = 0

    def update(self, done, total, title="", force=False):
        pass

    def finish(self):
        pass


class SyncProgress:
    """Shows "Syncing N of M" and a progress bar on a Prism OS iPod.

    Never raises: the first error is logged and the reporter switches
    itself off for the rest of the sync."""

    def __init__(self, mountpoint, min_interval=MIN_INTERVAL):
        self.path = os.path.join(mountpoint, PROGRESS_PATH)
        self.min_interval = min_interval
        self.last = 0.0
        self.total = 0
        self.fd = None
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            self._write("idle")                     # allocate the 512 bytes once
        except Exception as e:
            self._fail("couldn't create the progress file", e)

    def _fail(self, what, error):
        applog.log(f"PRISM: {what}, sync continues without on-iPod progress: {error!r}")
        self._close()

    def _close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def _write(self, state, done=0, total=0, title=""):
        os.pwrite(self.fd, build_record(state, done, total, title), 0)   # same sector every time
        os.fsync(self.fd)                                                # send it to the iPod now
        self.last = time.monotonic()

    def update(self, done, total, title="", force=False):
        """done = items finished so far. Throttled to one write per min_interval."""
        self.total = total
        if self.fd is None:
            return
        if not force and time.monotonic() - self.last < self.min_interval:
            return
        try:
            self._write("sync", done, total, title)
        except Exception as e:
            self._fail("couldn't update the progress file", e)

    def finish(self):
        """The sync is over: hide the bar, then remove the file."""
        if self.fd is not None:
            try:
                self._write("done")
            except Exception as e:
                applog.log(f"PRISM: couldn't write the final progress record: {e!r}")
            self._close()
        try:
            os.remove(self.path)
        except OSError:
            pass


def open_progress(mountpoint):
    """A progress reporter for a sync to `mountpoint`: a real one on a
    Prism OS 1.14+ iPod, otherwise one that does nothing."""
    info = prism_info(mountpoint) if mountpoint else None
    if not info:
        return _NoProgress()
    applog.log(f"PRISM: Prism OS {info['version'][0]}.{info['version'][1]} detected, "
               "showing sync progress on the iPod")
    return SyncProgress(mountpoint)
