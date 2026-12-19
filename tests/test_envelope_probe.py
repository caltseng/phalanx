import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from envelope_probe import outage_lock


class OutageLockTests(unittest.TestCase):
    def test_waiting_for_outage_lock_does_not_block_new_readers(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "probe.sqlite3"
            with closing(sqlite3.connect(path, timeout=0, autocommit=True)) as first:
                first.execute("CREATE TABLE probe (value)")
                first.execute("INSERT INTO probe VALUES (1)")
                first.execute("BEGIN")
                self.assertEqual(first.execute("SELECT value FROM probe").fetchone(), (1,))

                def read():
                    with closing(sqlite3.connect(path, timeout=0, autocommit=True)) as reader:
                        return reader.execute("SELECT value FROM probe").fetchone()

                def release_first_reader(_delay):
                    self.assertEqual(read(), (1,))
                    first.execute("ROLLBACK")

                with outage_lock(path, release_first_reader):
                    self.assertFalse(first.in_transaction)
                    with self.assertRaises(sqlite3.OperationalError) as failure:
                        read()
                    self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                self.assertEqual(read(), (1,))
