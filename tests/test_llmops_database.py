"""Backup publication and restore cleanup must fail safely without a Docker daemon."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from llmops.scripts.database import backup, restore_check


class DatabaseOperations(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "backup.dump"

    def dump(self, profile, *args, **kwargs):
        if "pg_dump" in args:
            kwargs["stdout"].write(b"PGDMP-test-archive")

    def test_backup_is_private_and_never_overwrites(self):
        with patch("llmops.scripts.database.compose", side_effect=self.dump) as command:
            backup("opc", self.path)
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.path.read_bytes(), b"PGDMP-test-archive")
            command.reset_mock()
            with self.assertRaises(FileExistsError):
                backup("opc", self.path)
            command.assert_not_called()

    def test_failed_dump_does_not_leave_a_completed_or_partial_backup(self):
        with patch("llmops.scripts.database.compose", side_effect=subprocess.CalledProcessError(1, "pg_dump")):
            with self.assertRaises(subprocess.CalledProcessError):
                backup("opc", self.path)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_archive_validation_failure_does_not_publish_backup(self):
        calls = 0

        def command(profile, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.dump(profile, *args, **kwargs)
            else:
                raise subprocess.CalledProcessError(1, "pg_restore")

        with patch("llmops.scripts.database.compose", side_effect=command):
            with self.assertRaises(subprocess.CalledProcessError):
                backup("opc", self.path)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_publication_race_does_not_overwrite_existing_file(self):
        def command(profile, *args, **kwargs):
            self.dump(profile, *args, **kwargs)
            self.path.write_bytes(b"another-backup")

        with patch("llmops.scripts.database.compose", side_effect=command):
            with self.assertRaises(FileExistsError):
                backup("opc", self.path)
        self.assertEqual(self.path.read_bytes(), b"another-backup")
        self.assertEqual(list(Path(self.temp.name).iterdir()), [self.path])

    def test_failed_restore_cleans_only_its_own_new_database(self):
        self.path.write_bytes(b"PGDMP-test-archive")

        def command(profile, *args, **kwargs):
            if "pg_restore" in args:
                raise subprocess.CalledProcessError(1, "pg_restore")

        with patch("llmops.scripts.database.compose", side_effect=command) as commands:
            with self.assertRaises(subprocess.CalledProcessError):
                restore_check("opc", self.path)
        created = commands.call_args_list[0].args[-1]
        self.assertRegex(created, r"^llmops_restore_[a-f0-9]{16}$")
        self.assertEqual(commands.call_args_list[-1].args[-1], created)
        self.assertIn("dropdb", commands.call_args_list[-1].args)

    def test_create_failure_never_drops_an_existing_database(self):
        self.path.write_bytes(b"PGDMP-test-archive")
        with patch("llmops.scripts.database.compose", side_effect=subprocess.CalledProcessError(1, "createdb")) as commands:
            with self.assertRaises(subprocess.CalledProcessError):
                restore_check("opc", self.path)
            self.assertEqual(commands.call_count, 1)

    def test_invalid_archive_is_rejected_before_database_creation(self):
        self.path.write_bytes(b"not-a-postgresql-archive")
        with patch("llmops.scripts.database.compose") as commands:
            with self.assertRaises(ValueError):
                restore_check("opc", self.path)
            commands.assert_not_called()

    def test_restore_stream_starts_at_the_archive_header_for_a_child_process(self):
        self.path.write_bytes(b"PGDMP-test-archive")

        def command(profile, *args, **kwargs):
            if "pg_restore" in args:
                subprocess.run([sys.executable, "-c",
                                "import sys; assert sys.stdin.buffer.read(5) == b'PGDMP'"],
                               stdin=kwargs["stdin"], check=True)
            return SimpleNamespace(stdout=b"t\n")

        with patch("llmops.scripts.database.compose", side_effect=command):
            restore_check("opc", self.path)
