"""Vercel entrypoint.

Vercel's Python runtime detects FastAPI from requirements.txt and loads the
top-level ASGI application named ``app`` from this file.
"""

from judge.server import app  # noqa: F401
