import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import database


class TestQueueOrder(unittest.TestCase):
    def test_queue_order_persists_and_migrates_existing_database(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "downloads.db"
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    """
                    CREATE TABLE videos (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        url TEXT UNIQUE,
                        status TEXT,
                        added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        filepath TEXT
                    )
                    """
                )
                conn.executemany(
                    "INSERT INTO videos (url, status) VALUES (?, 'queued')",
                    [("first",), ("second",), ("third",)],
                )
                conn.commit()
            finally:
                conn.close()

            with patch.object(database, "DB_PATH", db_path), patch.object(
                database, "_conn", None
            ):
                db = database.Database()
                try:
                    self.assertEqual(db.get_queued(), ["first", "second", "third"])
                    db.update_queue_order(["third", "first", "second"])
                    db.add_video("fourth", "queued")
                    self.assertEqual(
                        db.get_queued(),
                        ["third", "first", "second", "fourth"],
                    )
                finally:
                    db.conn.close()


if __name__ == "__main__":
    unittest.main()
