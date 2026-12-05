#!/usr/bin/env python3
"""Convenience entry point for the grant settlement HTTP backend.

Examples:
    python app.py --seed --port 8000
    python app.py --db /tmp/grant.db
"""

from grant_settlement.server import main

if __name__ == "__main__":
    raise SystemExit(main())
