"""scopemcp - one API (and one MCP server) for Tektronix, LeCroy and other oscilloscopes."""

from .base import Scope, ScopeError, UnsupportedFeature
from .factory import connect, list_resources, register_driver
from .models import *  # noqa: F401,F403

__all__ = ["Scope", "ScopeError", "UnsupportedFeature", "connect", "list_resources", "register_driver"]
try:
    from importlib.metadata import PackageNotFoundError, version as _version

    __version__ = _version("oscilloscope-mcp")  # single source: pyproject.toml
except PackageNotFoundError:  # running from a source tree without install
    __version__ = "0.0.0+unknown"
