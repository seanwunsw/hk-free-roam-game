"""PR D1 prep for prepared Open3Dhk sheets. Python only; the UE importer is D2.

For each BUILDING glTF:

- Textures are rewritten so both sides are powers of two and neither side
  exceeds 1024. A texture that already qualifies is linked through unchanged.
- `alphaMode` BLEND becomes MASK (UE Masked). OPAQUE is left alone. A texture
  URI that does not exist on disk is counted as unresolved and left in place.
- Collision proxies and the FarGrid flag come from `collision_proxies`.
  FarGrid means roof p98 − base > 30 m. D2 is what puts that building on the
  FarGrid (cell 102400 cm, range 500000 cm) and keeps it off MainGrid.

Outputs go to a directory the caller chooses. They are generated data and
must not be committed. A mesh-hash cache in that directory skips buildings
whose buffers have not changed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path

from PIL import Image

from tools.pipeline import collision_proxies as proxies
from tools.pipeline.terrain_tb import load_objects, read_tris

TEXTURE_CAP = 1024
MASK_CUTOFF = 0.5


def pot_size(width: int, height: int, cap: int = TEXTURE_CAP) -> tuple[int, int]:
    """Largest power-of-two size that does not upscale either side or exceed `cap`."""
    if width <= 0 or height <= 0:
        raise ValueError(f"texture size must be positive, got {width}x{height}")
    scale = min(1.0, cap / float(max(width, height)))

    def down(side: float) -> int:
        p = 1
        while p * 2 <= side * scale + 1e-6 and p * 2 <= cap:
            p *= 2
        return p

    return down(width), down(height)


def _is_pot(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def rewrite_materials_and_textures(src: Path, dst: Path, cap: int = TEXTURE_CAP) -> dict:
    """Copy one glTF to `dst`, retarget BLEND to MASK, and cap its images.

    Buffers are hard-linked (copied if the link fails). Returns counts; it does
    not raise on a missing image, so a LandsD omission stays visible in the report.
    """
    src = Path(src)
    dst = Path(dst)
    g = json.loads(src.read_text(encoding="utf-8"))
    dst.parent.mkdir(parents=True, exist_ok=True)
    stats = {
        "textures": 0,
        "resized": 0,
        "max_side": 0,
        "non_pot": 0,
        "blend_to_mask": 0,
        "translucent_left": 0,
        "unresolved": 0,
    }
    for mat in g.get("materials", []):
        if mat.get("alphaMode") == "BLEND":
            mat["alphaMode"] = "MASK"
            mat.setdefault("alphaCutoff", MASK_CUTOFF)
            stats["blend_to_mask"] += 1
        if mat.get("alphaMode") == "BLEND":
            stats["translucent_left"] += 1
    for image in g.get("images", []):
        uri = image.get("uri")
        if not uri or str(uri).startswith("data:"):
            continue
        src_img = src.parent / uri
        if not src_img.is_file():
            stats["unresolved"] += 1
            continue
        stats["textures"] += 1
        # LandsD tiles are large and are scaled down in this call. Decompression
        # bombs are not the threat here; a default Pillow cap would reject them.
        Image.MAX_IMAGE_PIXELS = None
        with Image.open(src_img) as im:
            im.load()
            w, h = im.size
            nw, nh = pot_size(w, h, cap)
            stats["max_side"] = max(stats["max_side"], nw, nh)
            if not _is_pot(nw) or not _is_pot(nh) or max(nw, nh) > cap:
                stats["non_pot"] += 1
            if (nw, nh) == (w, h):
                _link(src_img, dst.parent / uri)
                continue
            out_uri = str(Path(uri).with_suffix(".png"))
            out_path = dst.parent / out_uri
            out_path.parent.mkdir(parents=True, exist_ok=True)
            resized = im.convert("RGBA") if im.mode in ("P", "LA") else im
            resized = resized.resize((nw, nh), Image.Resampling.LANCZOS)
            if resized.mode == "CMYK":
                resized = resized.convert("RGB")
            resized.save(out_path, format="PNG")
            image["uri"] = out_uri
            image["mimeType"] = "image/png"
            stats["resized"] += 1
            stats["max_side"] = max(stats["max_side"], nw, nh)
    for buf in g.get("buffers", []):
        uri = buf.get("uri")
        if uri and not str(uri).startswith("data:"):
            src_buf = src.parent / uri
            if src_buf.is_file():
                _link(src_buf, dst.parent / uri)
            else:
                stats["unresolved"] += 1
    dst.write_text(json.dumps(g, separators=(",", ":")), encoding="utf-8")
    return stats


def _link(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _buffer_hash(gltf_path: Path) -> str:
    g = json.loads(gltf_path.read_text(encoding="utf-8"))
    h = hashlib.sha256()
    for buf in g.get("buffers", []):
        uri = buf.get("uri")
        if not uri or str(uri).startswith("data:"):
            h.update(gltf_path.read_bytes())
            continue
        blob = gltf_path.parent / uri
        h.update(blob.read_bytes() if blob.is_file() else b"")
    return h.hexdigest()


def _sheets(prepared: Path) -> list[Path]:
    prepared = Path(prepared)
    if (prepared / "objects.json").is_file():
        return [prepared]
    return [p for p in sorted(prepared.iterdir()) if p.is_dir() and (p / "objects.json").is_file()]


def prepare_sheet(sheet_dir: Path, out_dir: Path, cap: int = TEXTURE_CAP) -> dict:
    """Textures, materials, collision and the FarGrid flag for one prepared sheet."""
    sheet_dir = Path(sheet_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _, objects = load_objects(sheet_dir)
    cache_path = out_dir / "collision_cache.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
    tex_total = {"textures": 0, "resized": 0, "max_side": 0, "non_pot": 0, "blend_to_mask": 0, "translucent_left": 0, "unresolved": 0}
    built = []
    cache_hits = 0
    for obj in objects:
        if obj.get("class") != "BUILDING":
            continue
        src = sheet_dir / obj["file"]
        if not src.is_file():
            tex_total["unresolved"] += 1
            continue
        dst = out_dir / obj["file"]
        stats = rewrite_materials_and_textures(src, dst, cap)
        for key, value in stats.items():
            tex_total[key] = max(tex_total[key], value) if key == "max_side" else tex_total[key] + value
        digest = _buffer_hash(src)
        cached = cache.get(digest)
        if cached is not None:
            proxy = cached
            cache_hits += 1
        else:
            pts, tris = read_tris(dst)
            proxy = proxies.build_proxy(pts, tris)
            proxy["id"] = obj["id"]
            cache[digest] = proxy
        proxy = dict(proxy)
        proxy["id"] = obj["id"]
        proxy["file"] = obj["file"]
        built.append(proxy)
    cache_path.write_text(json.dumps(cache), encoding="utf-8")
    # The cache is for reruns. The per-building file is what D2 will read, without the masks.
    public = []
    for proxy in built:
        public.append({k: v for k, v in proxy.items() if k != "mask"})
    (out_dir / "collision.json").write_text(json.dumps({"buildings": public}, indent=1), encoding="utf-8")
    gate = proxies.summarise(public)
    report = {
        "sheet": sheet_dir.name,
        "buildings": len(public),
        "cache_hits": cache_hits,
        "textures": tex_total,
        "collision": gate,
        "far_grid": {
            "n": gate["far_grid"],
            "rule": f"roof p98 - base > {proxies.FAR_GRID_ABOVE_M:g} m",
            "cell_cm": 102400,
            "range_cm": 500000,
            "placed_by": "D2 (not this stage)",
        },
        "ok": bool(gate["ok"] and tex_total["translucent_left"] == 0 and tex_total["unresolved"] == 0 and tex_total["non_pot"] == 0),
    }
    (out_dir / "d1_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def prepare_tree(prepared: Path, out_dir: Path, cap: int = TEXTURE_CAP) -> dict:
    sheets = []
    for sheet in _sheets(Path(prepared)):
        sheets.append(prepare_sheet(sheet, Path(out_dir) / sheet.name, cap))
    # The collision gate is over every building, not per sheet.
    rows = []
    tex = {"textures": 0, "resized": 0, "max_side": 0, "non_pot": 0, "blend_to_mask": 0, "translucent_left": 0, "unresolved": 0}
    for sheet_dir in _sheets(Path(prepared)):
        doc = json.loads((Path(out_dir) / sheet_dir.name / "collision.json").read_text(encoding="utf-8"))
        rows.extend(doc["buildings"])
        one = json.loads((Path(out_dir) / sheet_dir.name / "d1_report.json").read_text(encoding="utf-8"))
        for key, value in one["textures"].items():
            tex[key] = max(tex[key], value) if key == "max_side" else tex[key] + value
    gate = proxies.summarise(rows)
    report = {
        "sheets": [s["sheet"] for s in sheets],
        "buildings": len(rows),
        "textures": tex,
        "collision": gate,
        "far_grid_n": gate["far_grid"],
        "ok": bool(gate["ok"] and tex["translucent_left"] == 0 and tex["unresolved"] == 0 and tex["non_pot"] == 0 and len(rows) > 0),
    }
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    (Path(out_dir) / "d1_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Open3Dhk D1 prep: textures, MASK materials, collision, FarGrid flag")
    parser.add_argument("--prepared", required=True, help="hkmap prepared directory, or one sheet directory")
    parser.add_argument("--out", required=True, help="generated output; do not commit it")
    parser.add_argument("--cap", type=int, default=TEXTURE_CAP)
    args = parser.parse_args(argv)
    report = prepare_tree(Path(args.prepared), Path(args.out), args.cap)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
