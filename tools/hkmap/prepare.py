"""Prepare one extracted Open3Dhk GLTF sheet for the UE import at 1:1.

- Keeps only the configured classes (BUILDING, INFRASTRUCTURE, WATERBODY, TERRAIN(TB) by default).
- Rebases each root node from HK1980 (E, h, -N) to the game frame by subtracting the origin:
  translation becomes (E - E0, h, -(N - N0)). Vertices are not touched (float32, local to the
  anchor), so the mesh stays 1:1 and changing the origin later only rewrites the anchors.
- Resolves buffer and image URIs, writing the real file name back into the glTF:
  1. case-insensitively (FME writes ".png" for files stored as ".PNG"; works on Windows only);
  2. for images only, by stem when the extension is wrong (6-SW-6C references ".jpg" for three
     files stored as ".png"): same stem, extension jpg/jpeg/png, exactly one candidate.
- Hard-links .bin and textures (copies if linking is impossible), writes the rewritten .gltf.
- A missing .bin is an error. A missing image is replaced by a 1x1 placeholder PNG and listed
  under "missing_images", but only if it is in the known-issues list
  (data/manifest/open3dhk.known_issues.json); any other missing image fails the sheet, so a
  LandsD refresh cannot add grey textures silently.
- Writes objects.json: id, class, HK1980 anchor, local anchor, triangle count, and a summary.
Texture caps, material overrides and collision proxies are a later stage (PR D1).
"""

from __future__ import annotations

import json
import os
import shutil
import struct
import zlib
from pathlib import Path
from urllib.parse import unquote

from .extract import OWNED
from .fsutil import replace_retry

DEFAULT_CLASSES = ("BUILDING", "INFRASTRUCTURE", "WATERBODY", "TERRAIN(TB)")
IMAGE_EXTS = (".jpg", ".jpeg", ".png")
MISSING_IMAGE = "hkmap_missing_image.png"
GREY = "808080"


class PrepareError(RuntimeError):
    pass


def rebase_matrix(m: list[float], e0: float, n0: float) -> list[float]:
    """glTF matrices are column-major: m[12], m[13], m[14] = (E, h, -N)."""
    out = list(m)
    out[12] = m[12] - e0
    out[14] = m[14] + n0
    return out


def placeholder_png(rgb: str = GREY) -> bytes:
    """A valid 1x1 RGB PNG of colour rgb ("rrggbb")."""
    try:
        px = bytes.fromhex(rgb)
    except ValueError:
        px = b""
    if len(px) != 3:
        raise PrepareError(f"missing_image_rgb must be 6 hex digits, got {rgb!r}")

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\x00" + px)) + chunk(b"IEND", b"")


def load_known_issues(path: Path | None) -> set[tuple[str, str, str]]:
    """{(sheet, object, uri)} of images known to be absent from the LandsD zips."""
    if path is None or not path.exists():
        return set()
    d = json.loads(path.read_text(encoding="utf-8"))
    return {(i["sheet"], i["object"], i["uri"]) for i in d.get("missing_images", [])}


def _link(src: Path, dst: Path) -> bool:
    """Hard link, or copy if the filesystem cannot. Returns True if it had to copy."""
    try:
        os.link(src, dst)
        return False
    except OSError:
        shutil.copy2(src, dst)
        return True


def _index(folder: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for f in folder.iterdir():
        if not f.is_file():
            continue
        k = f.name.lower()
        if k in files:
            raise PrepareError(f"{folder}: {files[k]!r} and {f.name!r} differ only in case")
        files[k] = f.name
    return files


def _resolve(files: dict[str, str], uri: str, image: bool) -> tuple[str | None, str]:
    """Return (real file name or None, how): how is "exact", "case" or "ext"."""
    name = unquote(uri).replace("\\", "/").split("/")[-1]
    real = files.get(name.lower())
    if real is not None:
        return real, "exact" if real == name else "case"
    stem, ext = os.path.splitext(name.lower())
    if image and ext in IMAGE_EXTS:
        cands = [files[stem + e] for e in IMAGE_EXTS if stem + e in files]
        if len(cands) == 1:
            return cands[0], "ext"
    return None, "missing"


def _triangles(g: dict) -> int:
    tris = 0
    for mesh in g.get("meshes", []):
        for p in mesh["primitives"]:
            if p.get("mode", 4) != 4:
                continue
            acc = g["accessors"][p["indices"]] if "indices" in p else g["accessors"][p["attributes"]["POSITION"]]
            tris += acc["count"] // 3
    return tris


def prepare_object(gltf: Path, out_dir: Path, e0: float, n0: float, rgb: str = GREY) -> tuple[dict, dict]:
    """Rewrite one object. Returns (objects.json row, counters)."""
    g = json.loads(gltf.read_text(encoding="utf-8"))
    files = _index(gltf.parent)
    n = {"case": 0, "ext": 0, "copied": 0}
    out_dir.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    missing: list[str] = []
    for kind, items in (("buffer", g.get("buffers", [])), ("image", g.get("images", []))):
        for item in items:
            uri = item.get("uri")
            if not uri or uri.startswith("data:"):
                continue
            real, how = _resolve(files, uri, kind == "image")
            if real is None:
                if kind == "buffer":
                    raise PrepareError(f"{gltf}: unresolved buffer {uri!r}")
                missing.append(uri)
                item["uri"] = MISSING_IMAGE
                continue
            if how in n:
                n[how] += 1
            item["uri"] = real
            used.add(real)
    for name in sorted(used):
        n["copied"] += _link(gltf.parent / name, out_dir / name)
    if missing:
        (out_dir / MISSING_IMAGE).write_bytes(placeholder_png(rgb))

    scene = g["scenes"][g.get("scene", 0)]
    anchors = []
    for ni in scene["nodes"]:
        node = g["nodes"][ni]
        if "matrix" not in node:
            raise PrepareError(f"{gltf}: root node {ni} has no matrix; expected FME's (E, h, -N) anchor")
        m = node["matrix"]
        anchors.append((m[12], m[13], -m[14]))
        node["matrix"] = rebase_matrix(m, e0, n0)
    (out_dir / gltf.name).write_text(json.dumps(g, separators=(",", ":")), encoding="utf-8")
    e, h, nn = anchors[0]
    row = {
        "id": gltf.stem,
        "E": round(e, 3),
        "N": round(nn, 3),
        "h": round(h, 3),
        "x_m": round(e - e0, 3),
        "y_m": round(nn - n0, 3),
        "tris": _triangles(g),
    }
    if missing:
        row["missing_images"] = missing
    return row, n


def prepare_sheet(
    src: Path,
    dst: Path,
    e0: float,
    n0: float,
    classes=DEFAULT_CLASSES,
    known_missing: set[tuple[str, str, str]] | None = None,
    missing_rgb: str = GREY,
) -> dict:
    """Build dst atomically (dst.tmp then rename). Returns a summary. dst must not exist.

    Raises PrepareError, leaving nothing behind, if an image is missing and not in known_missing.
    """
    if dst.exists():
        raise PrepareError(f"{dst} exists; run `hkmap clean --stage prepared --sheet {dst.name} --yes` first")
    known_missing = known_missing or set()
    placeholder_png(missing_rgb)  # validate the colour before doing any work
    tmp = dst.with_name(dst.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        objects = []
        totals = {"case": 0, "ext": 0, "copied": 0}
        unknown: list[str] = []
        for cls in classes:
            for gltf in sorted((src / cls).glob("*/*.gltf")) if (src / cls).is_dir() else []:
                row, n = prepare_object(gltf, tmp / cls / gltf.parent.name, e0, n0, missing_rgb)
                row["class"] = cls
                row["file"] = f"{cls}/{gltf.parent.name}/{gltf.name}"
                objects.append(row)
                for k in totals:
                    totals[k] += n[k]
                for uri in row.get("missing_images", []):
                    if (dst.name, gltf.parent.name, uri) not in known_missing:
                        unknown.append(f"{cls}/{gltf.parent.name}: {uri}")
        if unknown:
            raise PrepareError(
                f"{dst.name}: {len(unknown)} image(s) missing from the zip and not in the known-issues list: "
                + "; ".join(unknown[:10])
                + ". Check the zip; if LandsD really omits them, add them to data/manifest/open3dhk.known_issues.json"
            )
        n_missing = sum(len(o.get("missing_images", [])) for o in objects)
        summary = {
            "sheet": dst.name,
            "origin": [e0, n0],
            "classes": list(classes),
            "objects": len(objects),
            "triangles": sum(o["tris"] for o in objects),
            "uri_case_fixed": totals["case"],
            "uri_ext_fixed": totals["ext"],
            "missing_images": n_missing,
            "missing_images_known": n_missing,  # unknown ones fail above
            "files_copied_not_linked": totals["copied"],
            "max_abs_local_anchor_m": max((max(abs(o["x_m"]), abs(o["y_m"])) for o in objects), default=0.0),
        }
        (tmp / "objects.json").write_text(json.dumps({"summary": summary, "objects": objects}, indent=0), encoding="utf-8")
        (tmp / OWNED).write_text("created by tools/hkmap; `hkmap clean` may delete this directory\n", encoding="utf-8")
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    replace_retry(tmp, dst)
    return summary
