"""1:1 HK1980 game frame shared by the data pipeline and the in-game converter (shared/hk_frame.h)."""

from .frame import Frame, build_frame, load_config, load_frame

__all__ = ["Frame", "build_frame", "load_config", "load_frame"]
