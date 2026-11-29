"""tools/hkmap: downloader, extract, prepare and the CLI's idempotency. No network: a local HTTP server stands in for LandsD."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.hkmap import config as config_mod  # noqa: E402
from tools.hkmap import fetch, fsutil, stamps, main as hkmain  # noqa: E402
from tools.hkmap.extract import ExtractError, safe_extract  # noqa: E402
from tools.hkmap.prepare import PrepareError, load_known_issues, placeholder_png, prepare_sheet, rebase_matrix  # noqa: E402

PAYLOAD = bytes(range(256)) * 4096 * 4  # 4 MiB
STATE: dict = {}
QUIET = lambda *a: None  # noqa: E731


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _hdr(self, code, length, extra=None):
        self.send_response(code)
        self.send_header("Content-Length", str(length))
        self.send_header("ETag", STATE["etag"])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Last-Modified", "Fri, 23 Jan 2026 07:06:41 GMT")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def _error(self, code):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        if code in (429, 503):
            self.send_header("Retry-After", "1")
        self.end_headers()

    def do_HEAD(self):
        STATE["requests"] += 1
        STATE["heads"] += 1
        if STATE["head_codes"]:
            return self._error(STATE["head_codes"].pop(0))
        self._hdr(200, len(STATE["data"]))

    def do_GET(self):
        STATE["requests"] += 1
        STATE["gets"] += 1
        STATE["ranges"].append(self.headers.get("Range"))
        if STATE["get_codes"]:
            return self._error(STATE["get_codes"].pop(0))
        data = STATE["data"]
        rng = self.headers.get("Range")
        start = 0
        if rng and not STATE["ignore_range"] and self.headers.get("If-Range", STATE["etag"]) == STATE["etag"]:
            start = int(rng.split("=")[1].split("-")[0])
            if STATE["bad_content_range"]:
                # a broken proxy: claims a resume but sends the file from byte 0
                STATE["bad_content_range"] = False
                self._hdr(206, len(data), {"Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}"})
                self.wfile.write(data)
                return
            self._hdr(206, len(data) - start, {"Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}"})
        else:
            self._hdr(200, len(data))
        body = data[start:]
        if STATE["pause_after"] is not None:
            n, STATE["pause_after"] = STATE["pause_after"], None
            try:
                self.wfile.write(body[:n])
                self.wfile.flush()
                time.sleep(1.0)
            except OSError:
                pass
            return
        if STATE["trickle"]:
            STATE["trickle"] -= 1
            try:
                for i in range(0, 40_000, 1000):
                    self.wfile.write(body[i : i + 1000])
                    self.wfile.flush()
                    time.sleep(0.02)
            except OSError:
                pass
            return
        if STATE["short_body"] is not None:
            # every connection: send a few bytes, then close cleanly before Content-Length is reached
            self.wfile.write(body[: STATE["short_body"]])
            self.wfile.flush()
            self.close_connection = True
            return
        if STATE["reset_after"] is not None:
            # every connection: send a few bytes, then reset (RST) the connection
            import socket
            import struct as _struct

            self.wfile.write(body[: STATE["reset_after"]])
            self.wfile.flush()
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _struct.pack("ii", 1, 0))
            self.connection.close()
            return
        if STATE["drop_after"] is not None:
            body, STATE["drop_after"] = body[: STATE["drop_after"]], None
            self.wfile.write(body)
            self.wfile.flush()
            self.connection.shutdown(2)
            return
        self.wfile.write(body)


@pytest.fixture()
def server():
    STATE.clear()
    STATE.update(
        etag='"v1"', data=PAYLOAD, ignore_range=False, drop_after=None, trickle=0, gets=0, heads=0, requests=0,
        head_codes=[], get_codes=[], short_body=None, reset_after=None, bad_content_range=False, pause_after=None, ranges=[],
    )
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()


# ---------- fetch ----------

def test_fresh_download_records_trust_on_first_use_hash(server, tmp_path):
    e = fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert e["sha256"] == hashlib.sha256(PAYLOAD).hexdigest() and e["bytes"] == len(PAYLOAD) and e["etag"] == '"v1"'
    assert not (tmp_path / "a.zip.part").exists() and not (tmp_path / "a.zip.part.json").exists()


def test_dropped_connection_resumes_with_range(server, tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "_sleep", lambda s: None)
    STATE["drop_after"] = 300_000
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD and STATE["gets"] == 2


def test_trickling_connection_is_dropped_and_resumed(server, tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "_sleep", lambda s: None)
    STATE["trickle"] = 1
    lines: list[str] = []
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=lines.append, net=fetch.Net(stall_window=0.2, min_rate=1e6))
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD and STATE["gets"] == 2
    assert any(line.startswith("retry") and "KB/s over" in line for line in lines)


def test_a_server_that_keeps_trickling_fails_after_max_stalls_and_keeps_the_part(server, tmp_path):
    STATE["trickle"] = 100
    with pytest.raises(fetch.FetchError, match="server slow"):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, net=fetch.Net(stall_window=0.2, min_rate=1e6, max_stalls=3))
    assert STATE["gets"] == 3 and (tmp_path / "a.zip.part").stat().st_size > 0


def test_a_silent_connection_is_dropped_after_idle_timeout(server, tmp_path):
    STATE["pause_after"] = 200_000
    lines: list[str] = []
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=lines.append, net=fetch.Net(idle_timeout=0.3))
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD and STATE["gets"] == 2
    assert any("no data for" in line for line in lines)
    assert STATE["ranges"][1] == "bytes=200000-"


def test_head_transport_error_is_a_fetch_error_after_retries(tmp_path, monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(fetch, "_sleep", waits.append)
    with pytest.raises(fetch.FetchError, match="HEAD failed after 2 retries"):
        fetch.download("http://127.0.0.1:9/a.zip", tmp_path / "a.zip", {}, log=QUIET, net=fetch.Net(retries=2))
    assert len(waits) == 2


@pytest.mark.parametrize("code", [403, 404])
def test_permanent_http_errors_are_not_retried(server, tmp_path, monkeypatch, code):
    monkeypatch.setattr(fetch, "_sleep", lambda s: pytest.fail("must not back off on a 4xx"))
    STATE["head_codes"] = [code]
    with pytest.raises(fetch.FetchError, match=f"HTTP {code}"):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert STATE["heads"] == 1 and STATE["gets"] == 0
    STATE["get_codes"] = [code]
    with pytest.raises(fetch.FetchError, match=f"HTTP {code}"):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert STATE["gets"] == 1


def test_5xx_and_429_are_retried_honouring_retry_after(server, tmp_path, monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(fetch, "_sleep", waits.append)
    STATE["head_codes"] = [503]
    STATE["get_codes"] = [429, 500]
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD
    assert waits[0] == 1.0 and waits[1] == 1.0 and len(waits) == 3


def test_416_drops_the_part_and_restarts(server, tmp_path):
    with pytest.raises(fetch.FetchError):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, max_bytes=fetch.CHUNK)
    STATE["get_codes"] = [416]
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD
    assert STATE["ranges"][-1] == "bytes=0-"


def test_wrong_content_range_on_resume_restarts_instead_of_appending(server, tmp_path):
    with pytest.raises(fetch.FetchError):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, max_bytes=fetch.CHUNK)
    STATE["bad_content_range"] = True
    lines: list[str] = []
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=lines.append)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD
    assert any("Content-Range" in line for line in lines)


def test_verified_zip_is_not_rehashed_while_size_and_mtime_are_unchanged(tmp_path, monkeypatch):
    p = tmp_path / "a.zip"
    p.write_bytes(PAYLOAD)
    e = {"bytes": len(PAYLOAD), "sha256": hashlib.sha256(PAYLOAD).hexdigest()}
    assert fetch.is_verified(p, e)
    monkeypatch.setattr(fetch, "sha256_file", lambda path: pytest.fail("re-hashed"))
    before = sorted((f.name, f.stat().st_mtime_ns) for f in tmp_path.iterdir())
    assert fetch.is_verified(p, e)
    assert sorted((f.name, f.stat().st_mtime_ns) for f in tmp_path.iterdir()) == before
    os.utime(p, ns=(1, 1))
    monkeypatch.setattr(fetch, "sha256_file", lambda path: "0" * 64)
    with pytest.raises(fetch.FetchError, match="differs"):
        fetch.is_verified(p, e)


def test_net_settings_come_from_config():
    n = fetch.Net.from_config({"net": {"min_rate": 1000, "stall_window": 5, "max_stalls": 2, "idle_timeout": 7, "max_connections": 9}})
    assert (n.min_rate, n.stall_window, n.max_stalls, n.idle_timeout, n.retries, n.max_connections) == (1000.0, 5.0, 2, 7.0, 6, 9)


@pytest.mark.parametrize("sent", [0, 1000])
def test_server_closing_before_the_body_ends_backs_off_and_stops(server, tmp_path, monkeypatch, sent):
    # Repro of the review's loop: a clean close before Content-Length used to reset every counter
    # and reconnect at once, forever (12,787 GETs in 8 s at 0 bytes per connection).
    waits: list[float] = []
    monkeypatch.setattr(fetch, "_sleep", waits.append)
    STATE["short_body"] = sent
    with pytest.raises(fetch.FetchError, match="closing the connection early"):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, net=fetch.Net(max_stalls=4))
    assert STATE["gets"] == 4 and len(waits) == 3 and all(w >= 2 for w in waits)
    assert (tmp_path / "a.zip.part").stat().st_size == 4 * sent  # kept for the next run


def test_resets_after_a_little_progress_do_not_reset_the_retry_count(server, tmp_path, monkeypatch):
    # A connection reset after 1 KB used to count as progress, so `retries` never tripped.
    monkeypatch.setattr(fetch, "_sleep", lambda s: None)
    STATE["reset_after"] = 1000
    with pytest.raises(fetch.FetchError):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, net=fetch.Net(retries=3, max_stalls=3))
    assert STATE["gets"] <= 4


def test_max_connections_bounds_every_sheet(server, tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "_sleep", lambda s: None)
    STATE["short_body"] = 1000
    with pytest.raises(fetch.FetchError, match="after 5 connections"):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, net=fetch.Net(max_stalls=1000, max_connections=5))
    assert STATE["gets"] == 5


def test_resumes_from_a_part_left_by_an_earlier_run(server, tmp_path):
    with pytest.raises(fetch.FetchError):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, max_bytes=fetch.CHUNK)
    have = (tmp_path / "a.zip.part").stat().st_size
    assert 0 < have < len(PAYLOAD)
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD


def test_server_that_ignores_range_restarts_cleanly(server, tmp_path):
    with pytest.raises(fetch.FetchError):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, max_bytes=fetch.CHUNK)
    STATE["ignore_range"] = True
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD


def test_part_from_another_remote_version_is_dropped(server, tmp_path):
    with pytest.raises(fetch.FetchError):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET, max_bytes=fetch.CHUNK)
    STATE["etag"], STATE["data"] = '"v2"', PAYLOAD[::-1]
    fetch.download(server + "/a.zip", tmp_path / "a.zip", {}, log=QUIET)
    assert (tmp_path / "a.zip").read_bytes() == PAYLOAD[::-1]


def test_pinned_etag_change_stops_and_asks_for_repin(server, tmp_path):
    with pytest.raises(fetch.FetchError, match="re-pin"):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {"bytes": len(PAYLOAD), "etag": '"old"'}, log=QUIET)
    assert not (tmp_path / "a.zip").exists()


def test_hash_mismatch_is_quarantined_not_used(server, tmp_path):
    with pytest.raises(fetch.FetchError, match="SHA-256"):
        fetch.download(server + "/a.zip", tmp_path / "a.zip", {"sha256": "0" * 64}, log=QUIET)
    assert not (tmp_path / "a.zip").exists() and (tmp_path / "a.zip.part.bad").exists()


def test_verified_file_is_skipped_without_network(tmp_path):
    p = tmp_path / "a.zip"
    p.write_bytes(PAYLOAD)
    e = {"bytes": len(PAYLOAD), "sha256": hashlib.sha256(PAYLOAD).hexdigest()}
    assert fetch.download("http://127.0.0.1:9/never", p, e, log=QUIET) == e


def test_save_lock_does_not_rewrite_unchanged_content(tmp_path):
    p = tmp_path / "lock.json"
    assert fetch.save_lock(p, {"sheets": {}}) is True
    assert fetch.save_lock(p, {"sheets": {}}) is False


# ---------- extract ----------

def test_extract_rejects_zip_slip(tmp_path):
    z = tmp_path / "evil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("BUILDING/ok.gltf", "{}")
        zf.writestr("../../evil.txt", "x")
    with pytest.raises(ExtractError):
        safe_extract(z, tmp_path / "out")
    assert not (tmp_path / "out").exists() and not (tmp_path.parent / "evil.txt").exists()


def test_extract_keeps_only_the_configured_classes(tmp_path):
    z = tmp_path / "s.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("BUILDING/B1/B1.gltf", "{}")
        zf.writestr("GENERIC/G1/G1.gltf", "{}")
        zf.writestr("VEGETATION(TB)/V1/V1.bin", "x")
    assert safe_extract(z, tmp_path / "out", ["BUILDING", "TERRAIN(TB)"]) == 1
    assert (tmp_path / "out/BUILDING/B1/B1.gltf").exists()
    assert not (tmp_path / "out/GENERIC").exists() and not (tmp_path / "out/VEGETATION(TB)").exists()


def test_extract_is_atomic_and_does_nothing_the_second_time(tmp_path):
    z = tmp_path / "ok.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("BUILDING/B1/B1.gltf", "{}")
    assert safe_extract(z, tmp_path / "out") == 1
    assert safe_extract(z, tmp_path / "out") == -1


# ---------- prepare ----------

def _write_object(folder: Path, oid: str, e: float, h: float, n: float, image_uri: str, image_file: str) -> None:
    """A minimal FME-style object: root matrix (E, h, -N), one triangle, one image."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{oid}.bin").write_bytes(b"\0" * 48)
    (folder / image_file).write_bytes(b"img")
    g = {
        "asset": {"version": "2.0", "generator": "FME"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"matrix": [1, 0, 0, 0, 0, 0, -1, 0, 0, 1, 0, 0, e, h, -n, 1], "children": [1]}, {"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "mode": 4}]}],
        "accessors": [{"count": 3, "type": "VEC3", "componentType": 5126}, {"count": 3, "type": "SCALAR", "componentType": 5125}],
        "buffers": [{"uri": f"{oid}.bin", "byteLength": 48}],
        "images": [{"uri": image_uri}],
    }
    (folder / f"{oid}.gltf").write_text(json.dumps(g), encoding="utf-8")


def test_rebase_moves_only_the_anchor():
    m = [1, 0, 0, 0, 0, 0, -1, 0, 0, 1, 0, 0, 815751.188, 4.955, -828297.688, 1]
    r = rebase_matrix(m, 815750.0, 828800.0)
    assert r[:12] == m[:12] and r[15] == 1
    assert r[12] == pytest.approx(1.188) and r[13] == 4.955 and r[14] == pytest.approx(502.312)


def test_prepare_fixes_uri_case_rebases_and_filters_classes(tmp_path):
    src = tmp_path / "extract" / "6-SW-6B"
    _write_object(src / "BUILDING" / "B1", "B1", 815751.188, 4.955, 828297.688, "B1_001.png", "B1_001.PNG")
    _write_object(src / "VEGETATION(TB)" / "V1", "V1", 816125.0, 2.3, 828500.0, "V1_001.jpg", "V1_001.jpg")
    out = tmp_path / "prepared" / "6-SW-6B"
    s = prepare_sheet(src, out, 815750.0, 828800.0, ("BUILDING", "INFRASTRUCTURE"))
    assert s["objects"] == 1 and s["uri_case_fixed"] == 1 and s["triangles"] == 1
    g = json.loads((out / "BUILDING/B1/B1.gltf").read_text())
    assert g["images"][0]["uri"] == "B1_001.PNG" and (out / "BUILDING/B1/B1_001.PNG").exists()
    assert g["nodes"][0]["matrix"][12] == pytest.approx(1.188) and g["nodes"][0]["matrix"][14] == pytest.approx(502.312)
    row = json.loads((out / "objects.json").read_text())["objects"][0]
    assert (row["x_m"], row["y_m"], row["h"]) == (pytest.approx(1.188), pytest.approx(-502.312), 4.955)
    assert not (out / "VEGETATION(TB)").exists()


def test_prepare_resolves_a_wrong_image_extension_by_stem(tmp_path):
    # Real case: 6-SW-6C INFRASTRUCTURE I155542815603063A0 references _004.jpg; the zip has _004.png.
    src = tmp_path / "extract" / "S"
    _write_object(src / "INFRASTRUCTURE" / "I1", "I1", 815751.0, 5.0, 828297.0, "I1_004.jpg", "I1_004.png")
    out = tmp_path / "prepared" / "S"
    s = prepare_sheet(src, out, 815750.0, 828800.0)
    assert s["uri_ext_fixed"] == 1 and s["missing_images"] == 0
    g = json.loads((out / "INFRASTRUCTURE/I1/I1.gltf").read_text())
    assert g["images"][0]["uri"] == "I1_004.png" and (out / "INFRASTRUCTURE/I1/I1_004.png").exists()


def test_prepare_does_not_guess_when_two_extensions_match(tmp_path):
    src = tmp_path / "extract" / "S"
    _write_object(src / "BUILDING" / "B1", "B1", 815751.0, 5.0, 828297.0, "B1_001.jpeg", "B1_001.jpg")
    (src / "BUILDING/B1/B1_001.png").write_bytes(b"img")
    with pytest.raises(PrepareError, match="known-issues"):
        prepare_sheet(src, tmp_path / "prepared" / "S", 815750.0, 828800.0)


def test_prepare_fails_on_an_unlisted_missing_image_and_leaves_nothing(tmp_path):
    src = tmp_path / "extract" / "S"
    _write_object(src / "BUILDING" / "B1", "B1", 815751.0, 5.0, 828297.0, "missing.jpg", "other.jpg")
    with pytest.raises(PrepareError, match="not in the known-issues list"):
        prepare_sheet(src, tmp_path / "prepared" / "S", 815750.0, 828800.0)
    assert not (tmp_path / "prepared" / "S").exists() and not (tmp_path / "prepared" / "S.tmp").exists()


def test_prepare_uses_the_placeholder_for_a_known_missing_image(tmp_path):
    # Real case: 6-SW-6C/INFRASTRUCTURE/I155262807503063A0 references _00100.jpg, absent from the zip.
    src = tmp_path / "extract" / "S"
    _write_object(src / "BUILDING" / "B1", "B1", 815751.0, 5.0, 828297.0, "missing.jpg", "other.jpg")
    out = tmp_path / "prepared" / "S"
    s = prepare_sheet(src, out, 815750.0, 828800.0, known_missing={("S", "B1", "missing.jpg")}, missing_rgb="ff00ff")
    assert s["objects"] == 1 and s["missing_images"] == 1 and s["missing_images_known"] == 1
    g = json.loads((out / "BUILDING/B1/B1.gltf").read_text())
    png = (out / "BUILDING/B1" / g["images"][0]["uri"]).read_bytes()
    assert png == placeholder_png("ff00ff") and png != placeholder_png("808080")
    assert json.loads((out / "objects.json").read_text())["objects"][0]["missing_images"] == ["missing.jpg"]


def test_placeholder_png_is_a_valid_1x1_image_of_the_requested_colour():
    import struct
    import zlib

    png = placeholder_png("123456")
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", png[16:24]) == (1, 1)
    idat = png.index(b"IDAT")
    n = struct.unpack(">I", png[idat - 4 : idat])[0]
    assert zlib.decompress(png[idat + 4 : idat + 4 + n]) == b"\x00\x12\x34\x56"
    with pytest.raises(PrepareError):
        placeholder_png("grey")


def test_prepare_refuses_files_that_differ_only_in_case(tmp_path):
    src = tmp_path / "extract" / "S"
    _write_object(src / "BUILDING" / "B1", "B1", 815751.0, 5.0, 828297.0, "B1_001.png", "B1_001.png")
    (src / "BUILDING/B1/B1_001.PNG").write_bytes(b"other")
    if len(list((src / "BUILDING/B1").iterdir())) < 4:
        pytest.skip("case-insensitive filesystem")
    with pytest.raises(PrepareError, match="differ only in case"):
        prepare_sheet(src, tmp_path / "prepared" / "S", 815750.0, 828800.0)


def test_committed_known_issues_list_only_the_one_truly_missing_image():
    cfg = config_mod.load(local=Path(os.devnull + ".none"), env={})
    assert load_known_issues(cfg.known_issues_path) == {("6-SW-6C", "I155262807503063A0", "I155262807503063A0_00100.jpg")}


def test_prepare_fails_on_a_missing_buffer(tmp_path):
    src = tmp_path / "extract" / "S"
    _write_object(src / "BUILDING" / "B1", "B1", 815751.0, 5.0, 828297.0, "other.jpg", "other.jpg")
    (src / "BUILDING/B1/B1.bin").unlink()
    with pytest.raises(PrepareError, match="unresolved buffer"):
        prepare_sheet(src, tmp_path / "prepared" / "S", 815750.0, 828800.0)
    assert not (tmp_path / "prepared" / "S").exists()


# ---------- CLI ----------

def _cfg(tmp_path: Path, base: str) -> config_mod.Config:
    (tmp_path / "repo/data/manifest/regions").mkdir(parents=True)
    (tmp_path / "repo/data/manifest/regions/pilot.json").write_text(json.dumps({"sheets": ["T-1"]}))
    local = tmp_path / "local.toml"
    local.write_text(
        f'[paths]\nraw_dir = "{(tmp_path / "raw").as_posix()}"\nwork_dir = "{(tmp_path / "work").as_posix()}"\n'
        f'[open3dhk]\nurl_template = "{base}/api/3d-zip/{{fmt}}/{{sheet}}.zip?key={{key}}"\ndefault_region = "pilot"\n'
    )
    return config_mod.load(local=local, env={}, root=tmp_path / "repo")


def _sheet_zip() -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in {
            "BUILDING/B1/B1.bin": b"\0" * 48,
            "BUILDING/B1/B1_001.PNG": b"img",
            "GENERIC/G1/G1.bin": b"\0" * 4096,
        }.items():
            zf.writestr(name, data)
        g = {
            "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
            "nodes": [{"matrix": [1, 0, 0, 0, 0, 0, -1, 0, 0, 1, 0, 0, 815760.0, 5.0, -828590.0, 1]}],
            "meshes": [], "buffers": [{"uri": "B1.bin"}], "images": [{"uri": "B1_001.png"}],
        }
        zf.writestr("BUILDING/B1/B1.gltf", json.dumps(g))
    return buf.getvalue()


def _snapshot(root: Path) -> dict:
    return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


def test_build_then_rerun_offline_makes_no_requests_and_writes_nothing(server, tmp_path, monkeypatch):
    STATE["data"] = _sheet_zip()
    cfg = _cfg(tmp_path, server)
    assert hkmain.main(["build"], cfg=cfg, log=QUIET) == 0
    lock = json.loads(cfg.lock_path.read_text())
    assert lock["sheets"]["GLTF/T-1"]["sha256"] == hashlib.sha256(STATE["data"]).hexdigest()
    assert (cfg.stage_dir("prepared") / "T-1" / "BUILDING/B1/B1_001.PNG").exists()
    assert not (cfg.stage_dir("extract") / "T-1" / "GENERIC").exists()

    before = _snapshot(tmp_path)
    requests_before = STATE["requests"]

    def no_network(*a, **k):
        raise AssertionError("network used on an idempotent re-run")

    monkeypatch.setattr(fetch.urllib.request, "urlopen", no_network)
    assert hkmain.main(["build"], cfg=cfg, log=QUIET) == 0
    assert STATE["requests"] == requests_before
    assert _snapshot(tmp_path) == before


def test_changed_origin_requires_explicit_clean(server, tmp_path):
    STATE["data"] = _sheet_zip()
    cfg = _cfg(tmp_path, server)
    assert hkmain.main(["build"], cfg=cfg, log=QUIET) == 0
    cfg.data["frame"]["origin_e"] = 815000.0
    msgs: list[str] = []
    assert hkmain.main(["prepare"], cfg=cfg, log=msgs.append) == 1 and "clean" in msgs[-1]
    assert hkmain.main(["clean", "--stage", "prepared", "--sheet", "T-1"], cfg=cfg, log=QUIET) == 2  # needs --yes
    assert hkmain.main(["clean", "--stage", "prepared", "--sheet", "T-1", "--yes"], cfg=cfg, log=QUIET) == 0
    assert hkmain.main(["prepare"], cfg=cfg, log=QUIET) == 0
    assert cfg.zip_path("T-1").exists()  # clean never touches the zips


def test_clean_refuses_a_directory_hkmap_did_not_create(tmp_path, server):
    cfg = _cfg(tmp_path, server)
    foreign = cfg.stage_dir("extract") / "T-1"
    foreign.mkdir(parents=True)
    (foreign / "keep.txt").write_text("x")
    assert hkmain.main(["clean", "--stage", "extract", "--sheet", "T-1", "--yes"], cfg=cfg, log=QUIET) == 1
    assert (foreign / "keep.txt").exists()


def test_env_overrides_config(tmp_path):
    cfg = config_mod.load(local=tmp_path / "none.toml", env={"HK_RAW_DIR": "X:/raw", "HK_WORK_DIR": "Y:/work"})
    assert cfg.raw_dir == Path("X:/raw") and cfg.work_dir == Path("Y:/work")


def test_default_paths_and_origin_match_the_agreed_layout():
    cfg = config_mod.load(local=Path(os.devnull + ".none"), env={})
    assert cfg.raw_dir == Path("D:/HKData/raw") and cfg.work_dir == Path("E:/HKWork")
    assert cfg.origin == (815750.0, 828800.0)


def test_committed_lock_covers_the_pilot_region_and_is_small():
    cfg = config_mod.load(local=Path(os.devnull + ".none"), env={})
    lock = json.loads(cfg.lock_path.read_text())
    sheets = cfg.region_sheets("tuenmun-pilot")
    assert len(sheets) == 6
    for s in sheets:
        e = lock["sheets"][f"GLTF/{s}"]
        assert e["bytes"] > 0 and len(e["sha256"]) == 64 and e["etag"]
    assert cfg.lock_path.stat().st_size < 5 * 1024


def test_doctor_warns_but_passes_without_unreal(tmp_path, monkeypatch):
    from tools.hkmap import doctor

    cfg = _cfg(tmp_path, "http://127.0.0.1:9")
    lines: list[str] = []
    monkeypatch.setattr(doctor, "run", lambda c: [("python", True, ""), ("UE root", None, "")])
    assert hkmain.main(["doctor"], cfg=cfg, log=lines.append) == 0 and lines[1].startswith("warn")
    monkeypatch.setattr(doctor, "run", lambda c: [("disk", False, "")])
    assert hkmain.main(["doctor"], cfg=cfg, log=lines.append) == 1


def test_a_second_hkmap_fails_fast_while_one_holds_the_lock(tmp_path, server):
    cfg = _cfg(tmp_path, server)
    msgs: list[str] = []
    with fsutil.InstanceLock(cfg.work_dir / "open3dhk" / "hkmap.lock"):
        assert hkmain.main(["build"], cfg=cfg, log=msgs.append) == 3
    assert "another hkmap is running" in msgs[-1] and STATE["requests"] == 0
    assert hkmain.main(["status"], cfg=cfg, log=QUIET) == 0  # read-only commands do not lock


def test_missing_drive_stops_before_anything_is_written(tmp_path, server, monkeypatch):
    cfg = _cfg(tmp_path, server)
    cfg.data["paths"]["raw_dir"] = str(tmp_path / "raw")
    monkeypatch.setattr(hkmain.doctor, "_existing_parent", lambda p: None)
    msgs: list[str] = []
    assert hkmain.main(["fetch"], cfg=cfg, log=msgs.append) == 2
    assert "not found" in msgs[0] and STATE["requests"] == 0 and not (tmp_path / "work").exists()


def test_status_shows_missing_image_counts(server, tmp_path):
    STATE["data"] = _sheet_zip()
    cfg = _cfg(tmp_path, server)
    assert hkmain.main(["build"], cfg=cfg, log=QUIET) == 0
    msgs: list[str] = []
    hkmain.main(["status"], cfg=cfg, log=msgs.append)
    assert "missing images 0 (0 known)" in msgs[0]


def test_changing_prepare_code_invalidates_prepared_output(server, tmp_path, monkeypatch):
    STATE["data"] = _sheet_zip()
    cfg = _cfg(tmp_path, server)
    assert hkmain.main(["build"], cfg=cfg, log=QUIET) == 0
    monkeypatch.setattr(stamps, "code_hash", lambda *p: "different")
    msgs: list[str] = []
    assert hkmain.main(["prepare"], cfg=cfg, log=msgs.append) == 1 and "clean" in msgs[-1]


def test_rename_retries_while_a_virus_scanner_holds_the_file(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_text("x")
    real = os.replace
    calls = []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", flaky)
    monkeypatch.setattr(fsutil, "_sleep", lambda s: None)
    fsutil.replace_retry(a, b)
    assert b.read_text() == "x" and len(calls) == 3
