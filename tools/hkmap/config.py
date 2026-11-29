"""Configuration: tools/hkmap/config.toml, then hkmap.local.toml, then environment variables."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FILE = Path(__file__).with_name("config.toml")
LOCAL_FILE = REPO_ROOT / "hkmap.local.toml"

ENV_OVERRIDES = {
    "HK_RAW_DIR": ("paths", "raw_dir"),
    "HK_WORK_DIR": ("paths", "work_dir"),
    "HK_UE_ROOT": ("paths", "ue_root"),
    "HK_OPEN3DHK_KEY": ("open3dhk", "key"),
}


def _merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@dataclass(frozen=True)
class Config:
    data: dict = field(repr=False)
    root: Path = REPO_ROOT

    @property
    def raw_dir(self) -> Path:
        return Path(self.data["paths"]["raw_dir"])

    @property
    def work_dir(self) -> Path:
        return Path(self.data["paths"]["work_dir"])

    @property
    def ue_root(self) -> Path:
        return Path(self.data["paths"]["ue_root"])

    @property
    def o3(self) -> dict:
        return self.data["open3dhk"]

    @property
    def origin(self) -> tuple[float, float]:
        f = self.data["frame"]
        return float(f["origin_e"]), float(f["origin_n"])

    def repo_path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else self.root / p

    @property
    def lock_path(self) -> Path:
        return self.repo_path(self.o3["lock"])

    @property
    def known_issues_path(self) -> Path | None:
        rel = self.o3.get("known_issues")
        return self.repo_path(rel) if rel else None

    @property
    def missing_rgb(self) -> str:
        return str(self.data.get("prepare", {}).get("missing_image_rgb", "808080"))

    def region_sheets(self, name: str) -> list[str]:
        path = self.repo_path(self.o3["regions_dir"]) / f"{name}.json"
        return list(json.loads(path.read_text(encoding="utf-8"))["sheets"])

    # Layout under the two roots. Every directory hkmap writes is below one of these.
    def zip_path(self, sheet: str) -> Path:
        return self.raw_dir / "open3dhk" / self.o3["format"] / f"{sheet}.zip"

    def stage_dir(self, stage: str) -> Path:
        return self.work_dir / "open3dhk" / stage

    def stamp_path(self, stage: str, sheet: str) -> Path:
        return self.work_dir / "open3dhk" / "stamps" / stage / f"{sheet}.json"


def load(path: Path | None = None, local: Path | None = None, env: dict | None = None, root: Path = REPO_ROOT) -> Config:
    env = os.environ if env is None else env
    data = tomllib.loads((path or DEFAULT_FILE).read_text(encoding="utf-8"))
    local = LOCAL_FILE if local is None else local
    if local.exists():
        data = _merge(data, tomllib.loads(local.read_text(encoding="utf-8")))
    for var, (section, key) in ENV_OVERRIDES.items():
        if env.get(var):
            data.setdefault(section, {})[key] = env[var]
    return Config(data=data, root=root)
