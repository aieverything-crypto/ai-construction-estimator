"""Private job files shared by workers on one instance, with OS-owned processing locks.

The default is temporary local storage. AIAS_JOB_DIR can point to a private
mounted disk. This store does not coordinate separate hosts or replicas.
"""
import gzip
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl


VERSION = "2.3.3"
TTL = 3600
MAX_FINISHED = 8
_LOG = logging.getLogger("aias.jobs")
_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
# Retain the compatible 2.3.2 checkpoint directory on existing mounted disks.
_ROOT = Path(os.environ.get("AIAS_JOB_DIR") or tempfile.gettempdir()) / "aias-plan-jobs-v232"
_cleaner_guard = threading.Lock()
_cleaner_pid = None


def _prepare():
    if _ROOT.is_symlink():
        raise OSError("The job directory cannot be a symlink.")
    _ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        stat = _ROOT.stat()
        if stat.st_uid != os.geteuid() or stat.st_mode & 0o077:
            raise OSError("Use a private, writable folder for plan jobs.")


def directory(job_id):
    if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
        raise FileNotFoundError("Unknown job")
    return _ROOT / job_id


def _lock(path, wait=False):
    """An open handle owns the lock. Even SIGKILL releases it. No timeout guesses."""
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except (BlockingIOError, PermissionError):
        handle.close()
        if not wait:
            return None
    except BaseException:
        handle.close()
        raise
    while True:
        time.sleep(.35)
        handle = _lock(path)
        if handle is not None:
            return handle


def claim(job_id):
    return _lock(directory(job_id) / "owner.lock")


def processing_slot():
    # Serialize expensive drawing jobs across Gunicorn workers on small instances.
    # Polls, estimate requests and uploads do not acquire this lock.
    return _lock(_ROOT / "pdf.lock", wait=True)


def _write(path, data):
    """Readers can observe either complete version, never a partially written response."""
    tmp = path.with_name(path.name + ".part")
    try:
        writer = gzip.open(tmp, "wt", encoding="utf-8", compresslevel=1) if path.suffix == ".gz" else tmp.open("w", encoding="utf-8")
        with writer as stream:
            json.dump(data, stream, separators=(",", ":"), allow_nan=False)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _read(path):
    reader = gzip.open(path, "rt", encoding="utf-8") if path.suffix == ".gz" else path.open(encoding="utf-8")
    with reader as stream:
        return json.load(stream)


def publish(job, **changes):
    job.update(changes)
    _write(directory(job["job_id"]) / "status.json", job)


def status(job_id):
    return _read(directory(job_id) / "status.json")


def expired(job_id):
    return time.time() - (directory(job_id) / "status.json").stat().st_mtime >= TTL


def create(filename):
    _prepare()
    _start_cleaner()
    prune()
    job_id = str(uuid.uuid4())
    directory(job_id).mkdir(mode=0o700)
    job = dict(job_id=job_id, job_version=VERSION, filename=filename, status="queued",
               current_step="queued", progress=0, current_page=None, pages_processed=0,
               pages_target=0, total_pages=0, result=None, error=None)
    publish(job)
    return job_id


def save_pdf(job_id, stream):
    """Spool the upload in bounded chunks before the request stream closes."""
    dest = directory(job_id) / "source.pdf"
    tmp = dest.with_suffix(".part")
    try:
        with tmp.open("wb") as output:
            shutil.copyfileobj(stream, output, length=256 * 1024)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return dest


def save_page(job_id, page, *, draft=False):
    # Avoid a duplicate of the evidence block in both the base and the merged copy.
    record = dict(page)
    parsed = dict(page.get("parsed") or {})
    pre_qty = (page.get("pre_extracted") or {}).get("quantity_data") or {}
    qty = dict(parsed.get("quantity_data") or {})
    shared = []
    for key in ("raw_measurements", "raw_extractions"):
        if key in pre_qty and qty.get(key) is pre_qty[key]:
            qty.pop(key, None)
            shared.append(key)
    if shared:
        parsed["quantity_data"] = qty
        record["parsed"] = parsed
    folder = directory(job_id)
    number = page["page"]
    backup = folder / f"native{number:05d}.gz"
    _write(backup if draft else folder / f"p{number:05d}.gz", [record, shared])
    if not draft:
        backup.unlink(missing_ok=True)


def _read_page(path, number):
    page, shared = _read(path)
    if page.get("page") != number:
        raise ValueError("Unexpected checkpoint sequence")
    for key in shared:
        page["parsed"]["quantity_data"][key] = page["pre_extracted"]["quantity_data"][key]
    return page


def native_page(job_id, number):
    path = directory(job_id) / f"native{number:05d}.gz"
    return _read_page(path, number) if path.is_file() else None


def promote_native(job_id, number):
    """Recover verified page text without decoding a large page in the web server."""
    folder = directory(job_id)
    backup = folder / f"native{number:05d}.gz"
    if not backup.is_file():
        return False
    os.replace(backup, folder / f"p{number:05d}.gz")
    return True


def saved_count(job_id, target):
    """A checkpoint exists only after atomic rename. Never skip a missing sheet."""
    folder = directory(job_id)
    for number in range(1, target + 1):
        if not (folder / f"p{number:05d}.gz").is_file():
            return number - 1
    return target


def iter_pages(job_id, target):
    for number in range(1, target + 1):
        path = directory(job_id) / f"p{number:05d}.gz"
        yield _read_page(path, number)


def _cleanup_inputs(folder):
    for path in folder.iterdir():
        if path.name in ("status.json", "owner.lock", "report.gz", "full.gz"):
            continue
        path.unlink(missing_ok=True)


def finish(job, result=None, report=None, error=None):
    folder = directory(job["job_id"])
    if result is not None:
        _write(folder / "full.gz", result)
        _write(folder / "report.gz", report)
    state = "complete" if result is not None else "failed"
    publish(job, status=state, current_step=state, error=error, progress=100, current_page=None)
    try:
        _cleanup_inputs(folder)
        prune()
    except OSError:
        _LOG.warning("Plan job %s cleanup deferred", job["job_id"][:8])


def snapshot(job_id, view):
    """Only report an interruption when no worker owns the lock."""
    try:
        folder = directory(job_id)
        job = status(job_id)
        if job["status"] in ("processing", "queued"):
            lease = claim(job_id)
            if lease is not None:
                with lease:
                    job = status(job_id)
                    if job["status"] in ("processing", "queued") and (folder / "source.pdf").is_file():
                        job.update(status="paused", current_step="interrupted")
            else:
                return job
        if expired(job_id):
            return None
        if job["status"] == "complete":
            job["result"] = _read(folder / ("report.gz" if view == "report" else "full.gz"))
        return job
    except FileNotFoundError:
        return None


def prune():
    """Expire idle work and completed results. Never prune a live or queued worker."""
    cutoff = time.time() - TTL
    done, expired = [], []
    for folder in _ROOT.iterdir():
        if not _ID.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            stamp = (folder / "status.json").stat().st_mtime
            if stamp <= cutoff:
                expired.append(folder)
            elif status(folder.name)["status"] in ("complete", "failed"):
                done.append((stamp, folder))
        except FileNotFoundError:
            try:
                if folder.stat().st_mtime <= cutoff:
                    expired.append(folder)
            except FileNotFoundError:
                continue
    overflow = {folder for _, folder in sorted(done, reverse=True)[MAX_FINISHED:]}
    for folder in expired + list(overflow):
        try:
            lease = claim(folder.name)
            if lease is None:
                continue
            with lease:
                state = folder / "status.json"
                if folder not in overflow and state.exists() and state.stat().st_mtime > cutoff:
                    continue
                if os.name == "nt":
                    lease.close()
                shutil.rmtree(folder)
        except FileNotFoundError:
            pass


def _start_cleaner():
    global _cleaner_pid
    with _cleaner_guard:
        if _cleaner_pid == os.getpid():
            return
        def sweep():
            while True:
                time.sleep(300)
                try:
                    prune()
                except (OSError, ValueError):
                    _LOG.warning("Plan job cleanup deferred")
        threading.Thread(target=sweep, name="plan-cleanup", daemon=True).start()
        _cleaner_pid = os.getpid()


def initialize():
    """Also clear expired files after a whole-service restart on a mounted disk."""
    _prepare()
    prune()
    _start_cleaner()
