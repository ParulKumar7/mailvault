"""Command line options and locks."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from mailvault import cli, tools
from mailvault.web.session import InstanceLock, InstanceLockError, pid_alive
from tests.fakes import ACCOUNT


class CliLockTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.lock = self.root / "state" / "mailvault.lock"
        self.lock.parent.mkdir()
        self.other = SimpleNamespace(pid=os.getppid())  # a live process that is not us: the launching shell
        if not pid_alive(self.other.pid):
            self.skipTest("no live parent process to stand in for another MailVault")

    def args(self, *command):
        argv = ["mailvault", "--state", str(self.root / "state"), "--archive", str(self.root / "arch"),
                "--account", ACCOUNT, *command]
        with patch.object(sys, "argv", argv):
            return cli.command_line()

    def other_copy_running(self):
        # A real OS-held lock on its own handle: a pid written into the file is not enough to block (a crash
        # leaves such files behind), and without a real holder the mocked commands would actually run.
        self.holder = InstanceLock(self.lock)
        self.holder.acquire()
        self.addCleanup(self.holder.release)

    def lock_is_free(self):
        probe = InstanceLock(self.lock)
        try:
            probe.acquire()
        except InstanceLockError:
            return False
        probe.release()
        return True

    CHANGING = [("cleanup", "--apply"), ("batch", "has:attachment", "--apply"), ("thread", "t1", "--apply"),
                ("restore", "m2", "m1", "--apply"), ("undo", "op", "--apply"), ("undo-all", "--apply"),
                ("reinsert", "m1", "--apply"), ("optimize", "m1", "--apply"), ("resume", "op", "--apply"),
                ("drive-connect",)]

    def test_changing_commands_refuse_when_another_copy_runs(self):
        self.other_copy_running()
        for command in self.CHANGING:
            with self.subTest(command=command), patch.object(cli, "connect") as connect, \
                    patch("mailvault.storage.drive.connect_drive") as drive:
                with self.assertRaises(SystemExit) as caught:
                    cli.execute(self.args(*command))
                message = str(caught.exception)
                self.assertIn("Another MailVault", message)
                self.assertIn("Nothing was changed", message)
                connect.assert_not_called()
                drive.assert_not_called()
        self.assertTrue(self.holder.held)
        self.assertFalse(self.lock_is_free())  # their lock is untouched

    def test_plans_and_reads_are_not_blocked(self):
        self.other_copy_running()
        with patch.object(cli, "connect"), patch.object(cli.tools, "cleanup_plan", return_value={"ok": 1}):
            self.assertEqual(cli.execute(self.args("cleanup")), {"ok": 1})
        self.assertEqual(cli.execute(self.args("pending")), [])

    def test_lock_is_released_after_each_run(self):
        seen = []

        def undo_all(*a, **k):
            seen.append(self.lock_is_free())
            return []
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", side_effect=undo_all):
            cli.execute(self.args("undo-all", "--apply"))
        self.assertEqual(seen, [False])  # held while running
        self.assertTrue(self.lock_is_free())
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                cli.execute(self.args("undo-all", "--apply"))
        self.assertTrue(self.lock_is_free())

    def test_stale_lock_from_a_dead_process_is_replaced(self):
        self.lock.write_text(json.dumps({"pid": 3999999}), encoding="utf-8")
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", return_value=[]):
            self.assertEqual(cli.execute(self.args("undo-all", "--apply")), [])
        self.lock.write_text("garbage", encoding="utf-8")
        with patch.object(cli, "connect"), patch.object(cli.tools, "undo_all", return_value=[]):
            self.assertEqual(cli.execute(self.args("undo-all", "--apply")), [])
        self.assertTrue(self.lock_is_free())


class CliParityTests(TestCase):
    def test_parser_accepts_filters_on_cleanup_and_batch(self):
        for command in (["cleanup"], ["batch", "has:attachment"]):
            argv = ["mailvault", "--account", ACCOUNT, *command, "--types", "video,archives",
                    "--older-than-days", "30", "--name-pattern", "*.mov", "--min-bytes", "5"]
            with patch.object(sys, "argv", argv):
                args = cli.command_line()
            self.assertEqual((args.types, args.older_than_days, args.name_pattern, args.min_bytes),
                             (["video", "archives"], 30, "*.mov", 5))

    def test_bad_types_rejected(self):
        with patch.object(sys, "argv", ["mailvault", "--account", ACCOUNT, "cleanup", "--types", "bogus"]):
            with self.assertRaises(SystemExit):
                cli.command_line()

    def test_cleanup_plan_uses_filters(self):
        operations = MagicMock()
        operations.messages.list.return_value.execute.return_value = {"messages": [{"id": "m1"}]}
        operations.optimize.return_value = {"estimated_bytes_saved": 1, "by_type": {}}
        tools.cleanup_plan(operations, 5, 0, True, ["video"], 30, name_pattern="*.mov")
        self.assertIn("older_than:30d", operations.messages.list.call_args.kwargs["q"])
        kwargs = operations.optimize.call_args.kwargs
        self.assertEqual((kwargs["kinds"], kwargs["name_pattern"]), (["video"], "*.mov"))
