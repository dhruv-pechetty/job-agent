"""Persistence layer (SQLite today, designed to move to PostgreSQL later)."""

from database.database import Database, get_db  # noqa: F401

__all__ = ["Database", "get_db"]
