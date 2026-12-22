#!/usr/bin/env python3
"""Convenience runner delegating to Waitress (never Flask dev server)."""

from wsgi import main

if __name__ == "__main__":
    main()
