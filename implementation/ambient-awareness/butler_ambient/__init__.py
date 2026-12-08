"""Butler's local observation service. No device or network access on import."""

from ._build_info import build_commit, build_info

__version__ = "0.12.9"

__all__ = ["__version__", "build_commit", "build_info"]
