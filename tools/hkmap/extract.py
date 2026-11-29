"""Safe, atomic zip extraction: <out>.tmp then rename; rejects absolute paths and '..' (zip-slip).

zipfile verifies each member's CRC while reading, so a corrupt zip fails here, not in UE.
With `classes`, only members under those top-level folders are written (the pilot classes are
2.3 GB of a 9.4 GB full extract; GENERIC and the vegetation/infrastructure meshes are never read).
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path, PurePosixPath

from .fsutil import replace_retry

OWNED = ".hkmap-owned"


class ExtractError(RuntimeError):
    pass


def safe_extract(zip_path: Path, out_dir: Path, classes=None) -> int:
    """Return the number of members written, or -1 if out_dir already exists (nothing written).

    classes: top-level folder names to keep (None = everything).
    """
    if out_dir.exists():
        return -1
    tmp = out_dir.with_name(out_dir.name + ".tmp")
    if tmp.exists():
        shutil.rmtree(tmp)
    n = 0
    with zipfile.ZipFile(zip_path) as z:
        infos = z.infolist()
        for info in infos:
            p = PurePosixPath(info.filename.replace("\\", "/"))
            if p.is_absolute() or ".." in p.parts or (p.parts and ":" in p.parts[0]):
                raise ExtractError(f"unsafe path in {zip_path.name}: {info.filename}")
        keep = None if classes is None else set(classes)
        tmp.mkdir(parents=True)
        try:
            for info in infos:
                top = info.filename.replace("\\", "/").split("/", 1)[0]
                if keep is not None and top not in keep:
                    continue
                z.extract(info, tmp)
                n += 1
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    (tmp / OWNED).write_text("created by tools/hkmap; `hkmap clean` may delete this directory\n", encoding="utf-8")
    replace_retry(tmp, out_dir)
    return n
