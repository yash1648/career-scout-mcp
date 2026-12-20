"""Console entry point for `career-scout-mcp` and `python -m career_scout`.

The server module is imported *inside* :func:`main`, never at module import
time, so importing the package can never start a server as a side effect of
importing something else.

Contract with the server module (built in subtask 19): `career_scout.server`
must expose a zero-argument callable `main` that runs the MCP server over stdio.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from importlib import import_module

SERVER_MODULE = "career_scout.server"
SERVER_ENTRY_POINT = "main"


def _load_server_runner() -> Callable[[], None]:
    """Import the server lazily and return its `main` callable.

    Exits with an explicit message when the server does not exist yet or does
    not honour the entry-point contract, instead of leaking a bare ImportError.
    """
    try:
        server_module = import_module(SERVER_MODULE)
    except ModuleNotFoundError as error:
        if error.name != SERVER_MODULE:
            raise
        raise SystemExit(
            f"career-scout-mcp: server not yet implemented ({SERVER_MODULE} is missing). "
            "The MCP server is built in subtask 19."
        ) from error

    runner = getattr(server_module, SERVER_ENTRY_POINT, None)
    if not callable(runner):
        raise SystemExit(
            f"career-scout-mcp: {SERVER_MODULE} does not define a callable "
            f"`{SERVER_ENTRY_POINT}()`, which this entry point requires."
        )
    return runner


def main(argv: list[str] | None = None) -> None:
    """Run the career-scout MCP server over stdio, or dispatch CLI subcommands."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        from career_scout.cli import main as cli_main

        sys.exit(cli_main(args))

    runner = _load_server_runner()
    try:
        runner()
    except KeyboardInterrupt:
        # Ctrl-C is a normal shutdown for a stdio server, not an error.
        sys.exit(130)
    except BrokenPipeError:
        # The host application closed the pipe first; nothing left to serve.
        sys.exit(0)


if __name__ == "__main__":
    main()
