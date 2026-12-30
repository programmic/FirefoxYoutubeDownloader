import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from server import database
from server import download_worker
from server import config as config_module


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


class TestVideoNames(unittest.TestCase):
    def test_video_names_persist_in_database(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "downloads.db"
            with patch.object(database, "DB_PATH", db_path), patch.object(
                database, "_conn", None
            ):
                db = database.Database()
                try:
                    self.assertIsNone(db.get_video_name("video-id"))
                    db.set_video_name("video-id", "First title")
                    self.assertEqual(db.get_video_name("video-id"), "First title")
                    db.set_video_name("video-id", "Updated title")
                    self.assertEqual(db.get_video_name("video-id"), "Updated title")
                finally:
                    db.conn.close()

    def test_legacy_json_titles_are_imported_into_database(self):
        url = "https://www.youtube.com/watch?v=abcdefghijk&list=playlist"
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "downloads.db"
            legacy_path = Path(temp_dir) / "name_databank.json"
            legacy_path.write_text(
                "{"
                '"https://www.youtube.com/watch?v=abcdefghijk": "Conflicting legacy title",'
                '"https://www.youtube.com/watch?v=lmnopqrstuv": "Imported title"'
                "}",
                encoding="utf-8",
            )
            with patch.object(database, "DB_PATH", db_path), patch.object(
                database, "_conn", None
            ), patch.object(config_module, "LEGACY_TITLE_CACHE_PATH", legacy_path), patch.object(
                download_worker, "_LEGACY_TITLE_CACHE_IMPORTED", False
            ):
                try:
                    database.Database().set_video_name("abcdefghijk", "Database title")
                    self.assertEqual(
                        download_worker._load_title_from_database(url),
                        "Database title",
                    )
                    self.assertEqual(
                        download_worker._load_title_from_database(
                            "https://youtu.be/lmnopqrstuv"
                        ),
                        "Imported title",
                    )
                    self.assertEqual(
                        database.Database().get_video_name("abcdefghijk"),
                        "Database title",
                    )
                    legacy_path.write_text(
                        '{"https://www.youtube.com/watch?v=zyxwvutsrqp": "Late legacy title"}',
                        encoding="utf-8",
                    )
                    download_worker._LEGACY_TITLE_CACHE_IMPORTED = False
                    self.assertIsNone(
                        download_worker._load_title_from_database(
                            "https://www.youtube.com/watch?v=zyxwvutsrqp"
                        )
                    )
                finally:
                    database._conn.close()


class TestExistingOutputHandling(unittest.TestCase):
    def test_worker_skips_database_recorded_output_before_fetching_or_processing(self):
        url = "https://www.youtube.com/watch?v=abcdefghijk"
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "downloads.db"
            output_path = Path(temp_dir) / "existing.mkv"
            output_path.write_bytes(b"existing output")
            with patch.object(database, "DB_PATH", db_path), patch.object(
                database, "_conn", None
            ), patch.dict(config_module.CONFIG, {"skip_existing": True}, clear=False):
                db = database.Database()
                db.add_video(url, "queued")
                db.set_filepath(url, str(output_path))
                with patch.object(
                    download_worker,
                    "_fetch_video_title_async",
                    new=AsyncMock(),
                ) as fetch_title, patch.object(
                    download_worker,
                    "_download_async",
                    new=AsyncMock(),
                ) as download:
                    worker = download_worker.download_video(url)
                    try:
                        worker.send(None)
                    except StopIteration as completed:
                        result = completed.value
                    else:
                        worker.close()
                        self.fail("Existing-output skip should not suspend")

                self.assertEqual(result["reason"], "already_downloaded")
                self.assertEqual(db.get_status(url), "completed")
                fetch_title.assert_not_awaited()
                download.assert_not_awaited()
                db.conn.close()

    def test_final_output_is_replaced_or_suffixed_by_policy(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "video.mkv"
            target.write_text("old")
            replacement = Path(temp_dir) / "replacement.mkv"
            replacement.write_text("new")

            overwritten_path = download_worker._move_final_output(
                replacement,
                target,
                overwrite_existing=True,
            )
            self.assertEqual(overwritten_path, target)
            self.assertEqual(target.read_text(), "new")

            next_output = Path(temp_dir) / "new-video.mkv"
            next_output.write_text("original")
            source = Path(temp_dir) / "new-source.mkv"
            source.write_text("next")
            saved_path = download_worker._move_final_output(
                source,
                next_output,
                overwrite_existing=False,
            )
            self.assertEqual(saved_path.name, "new-video (2).mkv")
            self.assertEqual(next_output.read_text(), "original")
            self.assertEqual(saved_path.read_text(), "next")


if __name__ == "__main__":
    unittest.main()
