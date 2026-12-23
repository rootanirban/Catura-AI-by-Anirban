"""Keeps `uvicorn main:app` (your current Render start command) working."""
from app.main import app

__all__ = ["app"]
