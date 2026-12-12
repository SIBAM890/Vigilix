"""Start the Vigilix FastMCP demo server."""

from __future__ import annotations

import argparse

from src import server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("sse", "streamable-http"), default="sse")
    server.run_server(parser.parse_args().transport)


if __name__ == "__main__":
    main()

