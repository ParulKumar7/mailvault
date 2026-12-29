"""Free up space: what is planned and what is removed."""

from pathlib import Path

from mailvault import tools
from mailvault.gmail import operations as ops
from mailvault.storage.drive import DriveNotConnected
from tests.fakes import ACCOUNT, LabelGmail, RecoveryBase, Req, multi_raw


class FullGmail(LabelGmail):
    def list(self, userId, q=None, **kw):
        if q is None or "rfc822msgid:" in q:
            return super().list(userId, q, **kw)
        self.queries = getattr(self, "queries", []) + [q]
        return Req(self, "list", lambda: {"messages": [{"id": k} for k, v in self.msgs.items()
                                                       if "INBOX" in v["labelIds"]]})


class FakeDrive:
    kind = "drive"

    def __init__(self):
        self.up, self.files = True, {}

    def url(self, name, digest):
        return f"https://drive.google.com/file/d/{digest[:33]}/view?usp=drivesdk"

    def put(self, name, data, digest):
        if not self.up:
            raise DriveNotConnected("Google Drive is not connected. Connect it in Settings first.")
        self.files[digest] = data
        return self.url(name, digest)

    def spec(self):
        return {"kind": "drive", "folder_id": "folder123"}


class FreeUpSpaceTests(RecoveryBase):
    def setUp(self):
        super().setUp()
        self.drive = FakeDrive()
        self.gmail = FullGmail()
        self.ids = [self.gmail.add(multi_raw(f"Mail{i}"), thread=f"t{i}") for i in range(3)]
        self.ops = ops.GmailOperations(self.gmail, self.archive, self.journal, store_root=Path(self._t.name) / "store",
                                       drive=lambda folder=None: self.drive)
        self.filters = dict(min_bytes=100, kinds=["video"], name_pattern="*.mov", label=True)

    def plan(self, **over):
        kw = {**self.filters, **over}
        return tools.cleanup_plan(self.ops, 200, kw["min_bytes"], True, kw["kinds"], 30, links=kw.get("links", False),
                                  name_pattern=kw["name_pattern"], label=kw["label"])

    def test_plan_then_run_with_every_filter_agree(self):
        plan = self.plan()
        self.assertIn("older_than:30d", self.gmail.queries[-1])
        self.assertEqual(len(plan["candidates"]), 3)
        self.assertEqual(list(plan["by_type"]), ["video"])
        limits = {c["message_id"]: c["estimated_bytes_saved"] for c in plan["candidates"]}
        results = tools.batch_apply(self.ops, self.ids, 100, False, {i: True for i in self.ids}, ["video"], limits,
                                    name_pattern="*.mov", label=True)
        self.assertEqual([r["state"] for r in results], ["complete"] * 3)
        for result in results:
            operation = self.journal.get(result["operation"], ACCOUNT)
            copy = self.gmail.msgs[operation["details"]["candidate_id"]]
            self.assertNotIn(b'filename="clip.MOV"', copy["raw"])
            self.assertIn(b'filename="doc.pdf"', copy["raw"])
            self.assertIn(operation["details"]["label_id"], copy["labelIds"])
        self.assertEqual(len([x for x in self.gmail.labels_list if x["name"] == ops.PROCESSED_LABEL]), 1)

    def test_wider_filters_than_the_plan_are_refused(self):
        plan = self.plan()
        limits = {c["message_id"]: c["estimated_bytes_saved"] for c in plan["candidates"]}
        results = tools.batch_apply(self.ops, self.ids, 100, False, None, None, limits, name_pattern=None)
        self.assertIn("more than the plan", results[0]["error"])
        self.assertEqual([r["state"] for r in results[1:]], ["not attempted"] * 2)
        self.assertEqual(self.journal.history(ACCOUNT), [])
        self.assertTrue(all("TRASH" not in self.gmail.msgs[i]["labelIds"] for i in self.ids))

    def test_filters_that_exclude_everything_plan_nothing(self):
        for over in ({"min_bytes": 10 ** 6}, {"name_pattern": "*.zzz"}, {"kinds": ["images"]}):
            with self.subTest(over=over):
                plan = self.plan(**over)
                self.assertEqual(plan["candidates"], [])
                self.assertEqual(plan["nothing_to_remove"], 3)

    def test_drive_disconnects_mid_run_stops_cleanly(self):
        plan = self.plan(links=True)
        self.assertEqual(len(plan["candidates"]), 3)
        original_optimize, applied = self.ops.optimize, []

        def optimize(message_id, *args, **kwargs):
            if kwargs.get("apply"):
                applied.append(message_id)
                if len(applied) == 2:  # the first message is done; then the Drive connection is revoked
                    self.drive.up = False
            return original_optimize(message_id, *args, **kwargs)
        self.ops.optimize = optimize
        notes = {i: True for i in self.ids}
        results = tools.batch_apply(self.ops, self.ids, 100, False, notes, ["video"], links="drive",
                                    name_pattern="*.mov", label=True)
        self.assertEqual(results[0].get("state"), "complete", results)
        self.assertIn("error", results[1])
        self.assertNotIn("Traceback", results[1]["error"])
        self.assertEqual(results[2]["state"], "not attempted")
        self.assertEqual(self.journal.pending(ACCOUNT), [])  # nothing half-started: upload fails before the journal
        done = self.journal.get(results[0]["operation"], ACCOUNT)
        self.assertEqual(done["details"]["link_store"]["kind"], "drive")
        copy = self.gmail.msgs[done["details"]["candidate_id"]]["raw"]
        self.assertIn(b"drive.google.com", copy)
        for untouched in self.ids[1:]:
            self.assertIn("INBOX", self.gmail.msgs[untouched]["labelIds"])
            self.assertNotIn("TRASH", self.gmail.msgs[untouched]["labelIds"])
        self.assertEqual(len(self.gmail.msgs), 4)
        self.drive.up = True  # reconnected: the next run picks up the rest
        again = tools.batch_apply(self.ops, self.ids[1:], 100, False, notes, ["video"], links="drive",
                                  name_pattern="*.mov", label=True)
        self.assertEqual([r["state"] for r in again], ["complete", "complete"])
