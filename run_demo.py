"""Demo launcher for Vigilix: initializes SQLite WAL DB and starts FastMCP SSE server."""

from __future__ import annotations

import database
import server


def main() -> None:
    database.init_db()
    server.run_server()


if __name__ == "__main__":
    main()

