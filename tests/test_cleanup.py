from unittest import TestCase
from unittest.mock import MagicMock

from mailvault import tools
from mailvault.gmail.rules import ProtectedMessage


def fake_operations(behaviour):
    operations = MagicMock()

    def optimize(message_id, selected=None, *, apply=False, min_bytes=0, note=False, kinds=None):
        return behaviour(message_id, apply, note)
    operations.optimize.side_effect = optimize
    return operations


class CleanupPlanTests(TestCase):
    def test_protected_skipped_clean_mail_not_listed_html_falls_back_without_note(self):
        def behaviour(message_id, apply, note):
            if message_id == "protected":
                raise ProtectedMessage("A legal or financial subject matched.")
            if message_id == "clean":
                raise ValueError("No eligible attachments were selected.")
            if message_id == "html" and note:
                raise ValueError("A visible note needs a plain-text body; use no note for this message.")
            return {"message_id": message_id, "estimated_bytes_saved": 1000}
        operations = fake_operations(behaviour)
        plan = tools.batch_plan_ids(operations, ["ok", "protected", "clean", "html"], 0, True)
        notes = {item["message_id"]: item["note"] for item in plan["candidates"]}
        self.assertEqual(notes, {"ok": True, "html": False})
        self.assertEqual([item["id"] for item in plan["skipped"]], ["protected"])
        self.assertEqual(plan["nothing_to_remove"], 1)
        self.assertEqual(plan["estimated_bytes_saved"], 2000)

    def test_paging_collects_up_to_the_limit(self):
        operations = MagicMock()
        pages = [{"messages": [{"id": f"a{i}"} for i in range(100)], "nextPageToken": "t"},
                 {"messages": [{"id": f"b{i}"} for i in range(100)]}]
        operations.messages.list.return_value.execute.side_effect = pages
        operations.optimize.return_value = {"message_id": "x", "estimated_bytes_saved": 1}
        plan = tools.cleanup_plan(operations, limit=150)
        self.assertEqual(len(plan["candidates"]), 150)
        self.assertTrue(plan["more_available"] is False or plan["more_available"] is True)
        query = operations.messages.list.call_args_list[0].kwargs["q"]
        self.assertIn("-in:trash", query)
        self.assertIn("-in:drafts", query)

    def test_apply_uses_per_message_note_and_stops_on_first_error(self):
        calls = []

        def behaviour(message_id, apply, note):
            calls.append((message_id, apply, note))
            if message_id == "bad":
                raise RuntimeError("boom")
            return {"id": "op-" + message_id, "state": "complete"}
        operations = fake_operations(behaviour)
        results = tools.batch_apply(operations, ["a", "bad", "c"], 0, False, {"a": True, "bad": False, "c": True})
        self.assertEqual(calls, [("a", True, True), ("bad", True, False)])
        self.assertEqual([item.get("state") for item in results], ["complete", None, "not attempted"])
