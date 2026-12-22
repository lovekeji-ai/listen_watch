import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import main


class MemoTitleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "20261222 074441-8FC8E6FC.m4a"

    def make_db(self, title):
        conn = sqlite3.connect(str(Path(self.tmp.name) / "CloudRecordings.db"))
        conn.execute("CREATE TABLE ZCLOUDRECORDING (ZPATH TEXT, ZENCRYPTEDTITLE TEXT)")
        conn.execute("INSERT INTO ZCLOUDRECORDING VALUES (?, ?)", (self.path.name, title))
        conn.commit()
        conn.close()

    def title(self, tags):
        with patch.object(main, "MP4", return_value=SimpleNamespace(tags=tags)):
            return main.get_memo_title(self.path)

    def test_falls_back_to_voice_memos_db(self):
        self.make_db("录音 79")
        self.assertEqual(self.title({}), "录音 79")
        self.assertEqual(self.title(None), "录音 79")

    def test_embedded_title_wins(self):
        self.make_db("录音 79")
        self.assertEqual(self.title({"©nam": ["录音 7"]}), "录音 7")

    def test_missing_db_or_title_returns_none(self):
        self.assertIsNone(self.title({}))
        self.assertFalse((Path(self.tmp.name) / "CloudRecordings.db").exists())
        self.make_db(None)
        self.assertIsNone(self.title({}))


if __name__ == "__main__":
    unittest.main()
