"""career-scout-mcp — resume-driven job discovery across live portals.

Import side-effect free: nothing here starts a server or opens a network
connection. The MCP server itself lives in :mod:`career_scout.server` and is
imported on demand by :mod:`career_scout.__main__`.
"""

__version__ = "0.7.0"

__all__ = ["__version__"]
