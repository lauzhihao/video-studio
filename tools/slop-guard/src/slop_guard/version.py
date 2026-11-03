"""Version helpers for package and CLI metadata."""

from importlib.metadata import version

PACKAGE_NAME = "slop-guard"
try:
    PACKAGE_VERSION: str = version(PACKAGE_NAME)
except Exception:
    PACKAGE_VERSION: str = "0.1.0"
