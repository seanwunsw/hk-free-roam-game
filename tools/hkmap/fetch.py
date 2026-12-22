"""Resumable, verified Open3Dhk downloads.

- Writes <sheet>.zip.part plus a .part.json sidecar (ETag, size). Resumes with
  `Range: bytes=N-` and `If-Range: <etag>`; a part from a different remote object is dropped.
  A 206 whose Content-Range does not start at N, or a 416, drops the part and restarts.
- A pinned lock entry (bytes, etag) that no longer matches the server stops the run:
  LandsD updated the sheet and a human must re-pin it.
- SHA-256 is trust-on-first-use (the server publishes none): recorded on the first
  verified download, required to match afterwards. A mismatch is kept as .bad and never used.
- Success is an atomic rename. A verified file is skipped without any network request, and
  without re-hashing it when <zip>.verified.json says size and mtime are unchanged.
- Errors: 400/401/403/404/405/410 fail at once; 408/429/5xx and transport errors (HEAD
  included) are retried with back-off. Everything surfaces as FetchError, never a traceback.
- Slow servers (seen on the real one: 6-SW-6D sat at ~17 KB/s on one connection while a fresh
  connection got ~1.6 MB/s): a connection is dropped and resumed when it averages under
  min_rate over stall_window, or sends nothing for idle_timeout. A connection the server
  closes before the body is complete counts the same way, with back-off. After max_stalls such
  connections in a row (one that delivered 64 MiB first does not count) the sheet fails with
  the .part kept, so a re-run resumes. A sheet never makes more than max_connections GETs per run.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .fsutil import replace_retry

CHUNK = 1 << 20
UA = "hk-free-roam-game hkmap/0.1 (+https://github.com/seanwunsw/hk-free-roam-game)"
LOCK_FIELDS = ("bytes", "etag", "last_modified", "sha256")
GOOD_CONNECTION = 64 << 20  # a connection this productive resets the stall count
MIN_PROGRESS = 1 << 20  # a failed connection must have moved this much to reset the retry count
PERMANENT = {400, 401, 403, 404, 405, 410}
_sleep = time.sleep  # retry back-off; tests replace it


class FetchError(RuntimeError):
    pass


class Stalled(OSError):
    pass


class _Restart(Exception):
    """The .part cannot be resumed (416 or a wrong Content-Range); start from byte 0."""


@dataclass(frozen=True)
class Net:
    retries: int = 6  # consecutive transport/5xx failures without progress
    max_stalls: int = 8  # consecutive slow, silent or cut-short connections
    max_connections: int = 200  # GETs per sheet per run, whatever happens
    stall_window: float = 60.0  # seconds
    min_rate: float = 50_000.0  # bytes/s averaged over stall_window
    idle_timeout: float = 20.0  # seconds without a byte
    head_timeout: float = 60.0

    @classmethod
    def from_config(cls, o3: dict) -> "Net":
        keys = {"retries", "max_stalls", "max_connections", "stall_window", "min_rate", "idle_timeout", "head_timeout"}
        return cls(**{k: type(getattr(cls, k))(v) for k, v in o3.get("net", {}).items() if k in keys})


def url_for(template: str, fmt: str, sheet: str, key: str) -> str:
    return template.format(fmt=fmt, sheet=sheet, key=key)


def _request(url: str, method: str = "GET", headers: dict | None = None, timeout: float = 60):
    req = urllib.request.Request(url, method=method, headers={"User-Agent": UA, **(headers or {})})
    return urllib.request.urlopen(req, timeout=timeout)


def _retry_after(e: urllib.error.HTTPError) -> float | None:
    try:
        return min(120.0, float(e.headers.get("Retry-After")))
    except (TypeError, ValueError):
        return None


def _backoff(attempt: int, name: str, why: str, log, wait: float | None = None) -> None:
    wait = min(60, 2**attempt) + random.random() if wait is None else wait
    log(f"retry {name} in {wait:.0f}s ({why})")
    _sleep(wait)


def head(url: str, net: Net = Net(), log=print, name: str = "") -> dict:
    """HEAD with the same retry policy as the download. Raises FetchError only."""
    name = name or url.split("?")[0].rsplit("/", 1)[-1]
    attempt = 0
    while True:
        try:
            with _request(url, "HEAD", timeout=net.head_timeout) as r:
                return {
                    "bytes": int(r.headers["Content-Length"]),
                    "etag": r.headers.get("ETag"),
                    "last_modified": r.headers.get("Last-Modified"),
                }
        except urllib.error.HTTPError as e:
            if e.code in PERMANENT or 400 <= e.code < 500 and e.code not in (408, 429):
                raise FetchError(f"{name}: HTTP {e.code} {e.reason} on HEAD; not retrying") from e
            why, wait = f"HTTP {e.code}", _retry_after(e)
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            why, wait = f"{type(e).__name__}: {e}", None
        attempt += 1
        if attempt > net.retries:
            raise FetchError(f"{name}: HEAD failed after {net.retries} retries ({why})")
        _backoff(attempt, name, why, log, wait)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(CHUNK * 8), b""):
            h.update(b)
    return h.hexdigest()


def _cache_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".verified.json")


def _remember(dest: Path, digest: str) -> None:
    """Record that dest (at its current size and mtime) hashed to digest. Written only if it changed."""
    st = dest.stat()
    text = json.dumps({"sha256": digest, "bytes": st.st_size, "mtime_ns": st.st_mtime_ns}, sort_keys=True)
    p = _cache_path(dest)
    try:
        if p.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    p.write_text(text, encoding="utf-8")


def is_verified(dest: Path, expect: dict) -> bool:
    """True if dest matches a fully pinned entry. No network. Hashes only if size or mtime changed."""
    if not (expect.get("sha256") and expect.get("bytes")):
        return False
    if not dest.exists():
        return False
    st = dest.stat()
    if st.st_size != expect["bytes"]:
        return False
    try:
        c = json.loads(_cache_path(dest).read_text(encoding="utf-8"))
        if c == {"sha256": expect["sha256"], "bytes": st.st_size, "mtime_ns": st.st_mtime_ns}:
            return True
    except (OSError, ValueError):
        pass
    if sha256_file(dest) != expect["sha256"]:
        raise FetchError(f"{dest} exists but its SHA-256 differs from the lock; delete it by hand and re-run")
    _remember(dest, expect["sha256"])
    return True


_CR = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")


def _check_content_range(value: str | None, have: int, total: int) -> None:
    m = _CR.fullmatch((value or "").strip())
    if not m or int(m.group(1)) != have or (m.group(3) != "*" and int(m.group(3)) != total):
        raise _Restart(f"Content-Range {value!r} does not continue at byte {have} of {total}")


def download(
    url: str,
    dest: Path,
    expect: dict,
    *,
    net: Net = Net(),
    log=print,
    max_bytes: int | None = None,
) -> dict:
    """Download url to dest and return the lock entry. max_bytes is a test hook (simulated cut)."""
    if is_verified(dest, expect):
        log(f"skip  {dest.name} (verified)")
        return dict(expect)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    meta_path = dest.with_name(dest.name + ".part.json")

    remote = head(url, net, log, dest.name)
    if expect.get("bytes") and remote["bytes"] != expect["bytes"]:
        raise FetchError(f"{dest.name}: remote size {remote['bytes']} != pinned {expect['bytes']}; LandsD updated the sheet, re-pin")
    if expect.get("etag") and remote["etag"] and remote["etag"] != expect["etag"]:
        raise FetchError(f"{dest.name}: remote ETag {remote['etag']} != pinned {expect['etag']}; re-pin")

    if part.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        if meta.get("etag") != remote["etag"] or meta.get("bytes") != remote["bytes"]:
            log(f"drop  stale {part.name}")
            part.unlink()
    meta_path.write_text(json.dumps({"etag": remote["etag"], "bytes": remote["bytes"]}), encoding="utf-8")

    total = remote["bytes"]
    attempt = stalls = restarts = connections = 0
    fetched = 0
    while True:
        have = part.stat().st_size if part.exists() else 0
        if have == total:
            break
        if have > total:
            part.unlink()
            continue
        connections += 1
        if connections > net.max_connections:
            raise FetchError(
                f"{dest.name}: gave up after {net.max_connections} connections ({have} of {total} bytes); "
                ".part kept, re-run to resume"
            )
        headers = {"Range": f"bytes={have}-"}
        if remote["etag"]:
            headers["If-Range"] = remote["etag"]
        start_fetched = fetched
        try:
            with _request(url, headers=headers, timeout=net.idle_timeout) as r:
                resume = bool(have) and r.status == 206
                if resume:
                    _check_content_range(r.headers.get("Content-Range"), have, total)
                elif have:
                    log(f"warn  server ignored Range (HTTP {r.status}); restarting {dest.name}")
                with part.open("ab" if resume else "wb") as f:
                    t0 = last = win_t = time.time()
                    win_bytes = 0
                    while True:
                        b = r.read1(CHUNK)
                        if not b:
                            break
                        f.write(b)
                        fetched += len(b)
                        win_bytes += len(b)
                        if max_bytes is not None and fetched >= max_bytes:
                            raise FetchError("max_bytes reached (simulated interruption)")
                        now = time.time()
                        if now - win_t >= net.stall_window:
                            rate = win_bytes / (now - win_t)
                            if rate < net.min_rate:
                                raise Stalled(f"slow: {rate / 1e3:.0f} KB/s over {now - win_t:.0f}s")
                            win_t, win_bytes = now, 0
                        if now - last > 15:
                            log(f"      {dest.name} {f.tell() / 1e6:.0f}/{total / 1e6:.0f} MB {fetched / 1e6 / (now - t0 + 1e-9):.1f} MB/s")
                            last = now
            got = part.stat().st_size if part.exists() else 0
            if got >= total:
                attempt = stalls = 0
            else:
                # The server closed the connection cleanly before the body was complete.
                if fetched - start_fetched >= GOOD_CONNECTION:
                    stalls = 0
                stalls += 1
                if stalls >= net.max_stalls:
                    raise FetchError(
                        f"{dest.name}: server keeps closing the connection early ({stalls} in a row, "
                        f"{got} of {total} bytes); .part kept, re-run to resume"
                    )
                _backoff(stalls, dest.name, f"connection closed after {got} of {total} bytes", log)
        except FetchError:
            raise
        except _Restart as e:
            restarts += 1
            if restarts > 2:
                raise FetchError(f"{dest.name}: server keeps refusing to resume ({e}); .part dropped") from None
            log(f"warn  {dest.name}: {e}; restarting from 0")
            part.unlink(missing_ok=True)
        except urllib.error.HTTPError as e:
            if e.code == 416:
                restarts += 1
                if restarts > 2:
                    raise FetchError(f"{dest.name}: HTTP 416 again after a restart") from e
                log(f"warn  {dest.name}: HTTP 416 for bytes={have}-; restarting from 0")
                part.unlink(missing_ok=True)
                continue
            if e.code in PERMANENT or 400 <= e.code < 500 and e.code not in (408, 429):
                raise FetchError(f"{dest.name}: HTTP {e.code} {e.reason}; not retrying (.part kept)") from e
            attempt += 1
            if attempt > net.retries:
                raise FetchError(f"{dest.name}: gave up after {net.retries} retries (HTTP {e.code}); .part kept, re-run to resume") from e
            _backoff(attempt, dest.name, f"HTTP {e.code}", log, _retry_after(e))
        except (Stalled, TimeoutError) as e:
            if fetched - start_fetched >= GOOD_CONNECTION:
                stalls = 0  # a connection that delivered plenty before slowing down is not a bad server
            stalls += 1
            if stalls >= net.max_stalls:
                raise FetchError(
                    f"{dest.name}: server slow ({stalls} slow or silent connections in a row); try later, .part kept, re-run to resume"
                ) from e
            why = str(e) if isinstance(e, Stalled) else f"no data for {net.idle_timeout:.0f}s"
            log(f"retry {dest.name} now on a new connection ({why}; {stalls}/{net.max_stalls})")
        except (urllib.error.URLError, OSError) as e:
            if isinstance(getattr(e, "reason", None), TimeoutError):
                stalls += 1
                if stalls >= net.max_stalls:
                    raise FetchError(f"{dest.name}: server slow ({stalls} timeouts in a row); .part kept, re-run to resume") from e
            if fetched - start_fetched >= MIN_PROGRESS:
                attempt = 0  # real progress; only count consecutive failures
            attempt += 1
            if attempt > net.retries:
                raise FetchError(f"{dest.name}: gave up after {net.retries} retries: {e}; .part kept, re-run to resume") from e
            _backoff(attempt, dest.name, str(e), log)

    digest = sha256_file(part)
    if expect.get("sha256") and digest != expect["sha256"]:
        bad = part.with_name(part.name + ".bad")
        replace_retry(part, bad)
        raise FetchError(f"{dest.name}: SHA-256 {digest} != pinned {expect['sha256']} (kept as {bad.name})")
    replace_retry(part, dest)
    meta_path.unlink(missing_ok=True)
    _remember(dest, digest)
    entry = {k: expect[k] for k in expect if k not in LOCK_FIELDS}
    entry.update(bytes=total, etag=remote["etag"], last_modified=remote["last_modified"], sha256=digest)
    log(f"ok    {dest.name} {total / 1e6:.1f} MB sha256={digest[:16]}")
    return entry


def load_lock(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"source": "LandsD Open3Dhk individualised models via CSDI", "sheets": {}}


def save_lock(path: Path, lock: dict) -> bool:
    """Write only if the content changed. Returns True if written."""
    text = json.dumps(lock, indent=1, sort_keys=True) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    replace_retry(tmp, path)
    return True
