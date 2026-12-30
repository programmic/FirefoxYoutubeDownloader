# database.py
import sqlite3
import threading
from pathlib import Path

import sqlglot
from sqlglot import exp

from server.config import CONFIG

# Resolve relative to the project root, not the current working directory (H13)
DB_PATH = Path(__file__).resolve().parent.parent / CONFIG["database_file"]

# One shared connection for the whole process; the lock serialises access
_conn = None
_lock = threading.RLock()


def _get_connection():
    global _conn
    with _lock:
        if _conn is None:
            _conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA busy_timeout=30000")
        return _conn


class Database:

    def __init__(self):
        self.conn = _get_connection()
        self.create_tables()

    def _execute(self, sql: str, params=()):
        """Run one statement under the shared lock. Returns (rows, rowcount)."""
        with _lock:
            cursor = self.conn.execute(sql, params)
            rows = cursor.fetchall()
            self.conn.commit()
            return rows, cursor.rowcount

    def create_tables(self):
        self._execute(
            """
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT UNIQUE,
                status TEXT,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                filepath TEXT,
                queue_position INTEGER
            )
            """
        )
        self._execute(
            """
            CREATE TABLE IF NOT EXISTS video_names (
                video_id TEXT PRIMARY KEY,
                title TEXT NOT NULL
            )
            """
        )
        self._execute(
            """
            CREATE TABLE IF NOT EXISTS database_migrations (
                name TEXT PRIMARY KEY
            )
            """
        )
        # Migrate databases created before these columns existed.
        columns = [row[1] for row in self._execute("PRAGMA table_info(videos)")[0]]
        if "filepath" not in columns:
            self._execute("ALTER TABLE videos ADD COLUMN filepath TEXT")
        if "queue_position" not in columns:
            self._execute("ALTER TABLE videos ADD COLUMN queue_position INTEGER")

    def get_video_name(self, video_id: str):
        rows, _ = self._execute(
            "SELECT title FROM video_names WHERE video_id = ?",
            (video_id,),
        )
        return rows[0][0] if rows else None

    def set_video_name(self, video_id: str, title: str):
        self._execute(
            """
            INSERT INTO video_names (video_id, title) VALUES (?, ?)
            ON CONFLICT(video_id) DO UPDATE SET title = excluded.title
            """,
            (video_id, title),
        )

    def import_legacy_video_names(self, names: dict[str, str]):
        with _lock:
            migration_name = "legacy_name_databank_v1"
            applied = self.conn.execute(
                "SELECT 1 FROM database_migrations WHERE name = ?",
                (migration_name,),
            ).fetchone()
            if applied:
                return
            self.conn.executemany(
                "INSERT OR IGNORE INTO video_names (video_id, title) VALUES (?, ?)",
                names.items(),
            )
            self.conn.execute(
                "INSERT INTO database_migrations (name) VALUES (?)",
                (migration_name,),
            )
            self.conn.commit()

    def get_status(self, url: str):
        rows, _ = self._execute("SELECT status FROM videos WHERE url = ?", (url,))
        return rows[0][0] if rows else None

    def add_video(self, url: str, status: str):
        _, rowcount = self._execute(
            "INSERT OR IGNORE INTO videos (url, status) VALUES (?, ?)",
            (url, status),
        )
        return rowcount > 0

    def update_status(self, url: str, status: str):
        self._execute("UPDATE videos SET status = ? WHERE url = ?", (status, url))

    def set_filepath(self, url: str, filepath: str):
        self._execute("UPDATE videos SET filepath = ? WHERE url = ?", (filepath, url))

    def get_queued(self):
        rows, _ = self._execute(
            "SELECT url FROM videos WHERE status = 'queued' "
            "ORDER BY queue_position IS NULL, queue_position, id"
        )
        return [row[0] for row in rows]

    def update_queue_order(self, urls: list[str]):
        with _lock:
            self.conn.executemany(
                "UPDATE videos SET queue_position = ? "
                "WHERE url = ? AND status = 'queued'",
                ((position, url) for position, url in enumerate(urls)),
            )
            self.conn.commit()
    
    def remove_from_queue(self, url: str):
        self._execute(
            "UPDATE videos SET status = 'removed', queue_position = NULL "
            "WHERE url = ? AND status = 'queued'",
            (url,),
        )

    def is_done(self, url: str):
        """True if the video finished and its output file (if one was recorded) still exists."""
        rows, _ = self._execute("SELECT status, filepath FROM videos WHERE url = ?", (url,))
        if not rows:
            return False
        status, filepath = rows[0]
        if status not in ("completed", "downloaded"):
            return False
        # rows from older versions have no filepath: trust the status
        return not filepath or Path(filepath).is_file()

    def has_existing_file(self, url: str):
        """True when the database records an output file for this URL and it still exists."""
        rows, _ = self._execute(
            "SELECT filepath FROM videos WHERE url = ?",
            (url,),
        )
        return bool(rows and rows[0][0] and Path(rows[0][0]).is_file())

    def claim(self, url: str):
        """Atomically mark a video as 'downloading'. False if someone else already did (H12)."""
        _, rowcount = self._execute(
            "UPDATE videos SET status = 'downloading' "
            "WHERE url = ? AND COALESCE(status, '') != 'downloading'",
            (url,),
        )
        return rowcount > 0

    def reset_interrupted(self):
        """Videos left on 'downloading' by a crash/restart go back to 'queued' (H2)."""
        _, rowcount = self._execute(
            "UPDATE videos SET status = 'queued' WHERE status = 'downloading'"
        )
        return rowcount

    def validate_sql_command(self, command: str):
        """Check if the SQL command is a read-only SELECT statement.

        Args:
            command (str): The SQL command to validate.

        Returns:
            bool: True if the command is read-only, False otherwise.
        """

        if not command or not command.strip():
            return False

        try:
            statements = sqlglot.parse(command)

            if not statements:
                return False

            for statement in statements:
                if statement is None or not isinstance(statement, exp.Query):
                    return False

                # Reject SELECT INTO and locking clauses.
                if statement.find(exp.Into) or statement.find(exp.Lock):
                    return False

            return True

        except sqlglot.errors.ParseError:
            return False


    def get_custom(self, command:str) -> list[tuple]:
        """Returns the rows of a custom SQL command.

        Args:
            command (str): The SQL command to execute.

        Returns:
            list[tuple]: The rows returned by the SQL command.
        """
        if self.validate_sql_command(command):
            rows, _ = self._execute(command)
            return rows
        else:
            raise ValueError("Invalid SQL command. Only read-only SELECT statements are allowed.")

    def get_failed(self):
        rows, _ = self._execute("SELECT url FROM videos WHERE status != 'completed' AND status != 'downloaded' ORDER BY id")
        return [row[0] for row in rows]

    def get_successful(self):
        rows, _ = self._execute("SELECT url FROM videos WHERE status = 'completed' OR status = 'downloaded' ORDER BY id")
        return [row[0] for row in rows]
    
    def get_not_done(self):
        rows, _ = self._execute("SELECT url FROM videos WHERE status != 'completed' AND status != 'downloaded' ORDER BY id")
        return [row[0] for row in rows]