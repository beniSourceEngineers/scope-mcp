"""scopemcp - one API (and one MCP server) for Tektronix, LeCroy and other oscilloscopes."""

from .base import Scope, ScopeError, UnsupportedFeature
from .factory import connect, list_resources, register_driver
from .models import *  # noqa: F401,F403

__all__ = ["Scope", "ScopeError", "UnsupportedFeature", "connect", "list_resources", "register_driver"]
__version__ = "0.1.0"
