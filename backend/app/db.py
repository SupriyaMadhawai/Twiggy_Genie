"""SQLite schema and transaction helper."""
import os
import sqlite3
from contextlib import contextmanager

from .catalog import ROOT_DIR

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  user_id TEXT PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT,
  diet TEXT NOT NULL, allergens TEXT NOT NULL, city TEXT NOT NULL,
  budget REAL, address TEXT, lat REAL, lng REAL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (
  token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users ON DELETE CASCADE,
  expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cart_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT NOT NULL REFERENCES users ON DELETE CASCADE,
  dish_id TEXT NOT NULL, quantity INTEGER NOT NULL CHECK(quantity BETWEEN 1 AND 20),
  UNIQUE(user_id, dish_id));
CREATE TABLE IF NOT EXISTS confirmations (
  confirmation_id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users ON DELETE CASCADE,
  cart_snapshot TEXT NOT NULL, total REAL NOT NULL, expires_at TEXT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0, high_value_prompted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS orders (
  order_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users ON DELETE CASCADE,
  restaurant_id TEXT NOT NULL, total REAL NOT NULL, eta_minutes INTEGER NOT NULL,
  cancelled INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_items (
  order_id TEXT NOT NULL REFERENCES orders ON DELETE CASCADE,
  dish_id TEXT NOT NULL, name TEXT NOT NULL, price REAL NOT NULL, quantity INTEGER NOT NULL,
  PRIMARY KEY(order_id, dish_id));
CREATE TABLE IF NOT EXISTS agent_sessions (
  user_id TEXT PRIMARY KEY REFERENCES users ON DELETE CASCADE, state TEXT NOT NULL);
"""


def path():
    return os.getenv("TWIGGY_DB_PATH", str(ROOT_DIR / "twiggy_v3.db"))


@contextmanager
def tx():
    """One write-locked transaction: commit on success, roll back on any error."""
    conn = sqlite3.connect(path(), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init():
    conn = sqlite3.connect(path())
    conn.executescript(SCHEMA)
    conn.close()
