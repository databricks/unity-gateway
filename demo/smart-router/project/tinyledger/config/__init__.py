"""Configuration entry points shared by the CLI and library callers."""

from .loader import Settings, load_settings

__all__ = ["Settings", "load_settings"]
