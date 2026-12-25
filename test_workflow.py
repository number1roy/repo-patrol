"""Exercise the queue and the write guards without contacting GitCode."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import hourly as h


class Workflow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(h, "DB", Path(temp.name) / "test.sqlite3"))
        self.clock = self.enterContext(patch.object(h, "now", return_value=h.START + timedelta(hours=3)))
        self.api = self.enterContext(patch.object(h, "api", side_effect=self.request))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.db = h.connect()
        self.addCleanup(self.db.close)
        self.item = dict(id=11, number="5", created_at=h.START.isoformat(), title="demo", labels=[],
                         draft=False, state="open", head={"sha": "a" * 40})
        self.rows = [self.item]
        self.notes = []
        self.posts = []
        self.reject_label = False

    def note(self, author, body, **extra):
        note = dict(id=len(self.notes) + 1, user={"login": author}, body=body,
                    created_at=h.now().isoformat(), **extra)
        self.notes.append(note)
        return note

    def request(self, url, payload=None):
        self.assertTrue(url.startswith(h.ROOT + "/"))
        path, _, query = url.partition("?")
        if payload is not None:
            self.posts.append(payload)
            if path.endswith("/labels"):
                if self.reject_label:
                    raise RuntimeError("HTTP 403")
                self.item["labels"].append({"name": payload[0]})
                return []
            self.assertTrue(path.endswith("/comments"))
            return self.note(h.USER, payload["body"])
        if query and not query.endswith("&page=1"):
            return []
        if path.endswith("/comments"):
            return self.notes
        if path.endswith("/labels"):
            return [{"id": 1, "name": "bug"}, {"id": 2, "name": "rfc"}]
        if path.endswith("/5"):
            return self.item
        return self.rows

    def test_late_arrival_and_malformed_sibling(self):
        self.rows.append(dict(id=14, number="9", created_at=h.now().isoformat()))
        self.assertTrue(h.collect("issues", h.now()))
        self.rows += [dict(id=12, created_at="invalid"), dict(self.item, id=13, number="8")]
        self.assertFalse(h.collect("issues", h.now()))
        self.assertEqual({r[1] for r in h.pending(self.db)}, {"5", "8"})
        self.rows.pop(2)
        self.assertTrue(h.collect("issues", h.now() + timedelta(hours=1)))
        self.assertEqual(sorted(r[1] for r in h.pending(self.db)), ["5", "8", "9"])

    def test_partial_success_and_recovery(self):
        self.reject_label = True
        data = {}
        h.handle_issue("5", data, "bug")
        self.assertTrue(data["replied"])
        self.assertFalse(data["done"])
        self.reject_label = False
        h.handle_issue("5", data, "bug")
        self.assertTrue(data["done"])
        h.handle_issue("5", {}, "bug")
        self.assertEqual(self.posts, [["bug"], {"body": "感谢反馈，已关注到该问题"}, ["bug"]])

    def test_silent_rfc(self):
        self.item.update(title="[RFC] idea", issue_type="Bug-Report")
        data = {}
        h.handle_issue("5", data, "bug")
        self.assertEqual(self.posts, [["rfc"]])
        self.assertTrue(data["done"])

    def test_wait_incremental_and_head_change(self):
        self.note(h.BOT, "old")
        data = {}
        h.review_request("5", data)
        h.review_request("5", data)
        self.assertEqual(self.posts, [{"body": "@review-bot"}])
        self.clock.return_value += timedelta(seconds=599)
        self.note(h.BOT, "new", commit_id="a" * 40)
        calls = self.api.call_count
        h.review_result("5", data)
        self.assertEqual(calls, self.api.call_count)
        self.clock.return_value += timedelta(seconds=1)
        h.review_result("5", data)
        self.assertIn('"body": "new"', self.output.getvalue())
        self.assertNotIn('"body": "old"', self.output.getvalue())
        self.item["head"]["sha"] = "b" * 40
        with self.assertRaises(ValueError):
            h.review_result("5", data, ("b" * 40, "3"))
        self.note(h.BOT, "confirmed", commit_id="b" * 40)
        h.review_result("5", data, ("b" * 40, "4"))
        self.assertTrue(data["done"])

    def test_partial_comment_receipt_waits_for_readback_and_never_reposts(self):
        def partial(url, payload=None):
            result = self.request(url, payload)
            return {"id": result["id"]} if payload else result

        self.api.side_effect = partial
        data = {}
        h.review_request("5", data)
        h.review_request("5", data)
        self.clock.return_value += timedelta(seconds=599)
        calls = self.api.call_count
        h.review_result("5", data)
        self.assertEqual(calls, self.api.call_count)
        self.clock.return_value += timedelta(seconds=1)
        self.note(h.BOT, "after partial receipt", commit_id="a" * 40)
        h.review_result("5", data)
        self.assertEqual(data["sent"], self.notes[0]["created_at"])
        self.assertIn("after partial receipt", self.output.getvalue())
        self.assertEqual(self.posts, [{"body": "@review-bot"}])

    def test_discussion_id_receipt_resolves_to_numeric_trigger(self):
        discussion = "c" * 40
        trigger = self.note(h.USER, "@" + h.BOT, discussion_id=discussion)
        data = dict(sent=trigger["created_at"], verify_since=trigger["created_at"],
                    comment=discussion, head="a" * 40, reused=False,
                    due=(h.now() + timedelta(minutes=10)).isoformat())
        self.clock.return_value += timedelta(minutes=10)
        self.note(h.USER, "review-bot · `aaaaaaaaaa`\n\n<!-- review-twin:review-bot:1 -->")
        h.review_result("5", data)
        self.assertEqual(data["comment"], trigger["id"])
        self.assertNotIn("verify_since", data)
        h.review_result("5", data, ("a" * 40, "2"))
        self.assertTrue(data["done"])
        self.assertFalse(self.posts)

    def test_review_twin_needs_owner_trigger_and_current_revision(self):
        data = {}
        h.review_request("5", data)
        self.clock.return_value += timedelta(minutes=10)
        body = "review-bot · `aaaaaaaaaa`\n\n<!-- review-twin:review-bot:1 -->"
        self.note("other", body)
        self.note(h.USER, body.replace(":1 -->", ":99 -->"))
        self.note(h.USER, body.replace("aaaaaaaaaa", "bbbbbbbbbb"))
        self.note(h.USER, body)
        for rejected in ("2", "3", "4"):
            with self.assertRaises(ValueError):
                h.review_result("5", data, ("a" * 40, rejected))
        h.review_result("5", data, ("a" * 40, "5"))
        self.assertTrue(data["done"])

    def test_approval_and_duplicate_page(self):
        self.item["labels"] = [{"name": "approved"}, {"name": "lgtm"}]
        data = {}
        h.review_request("5", data)
        self.assertTrue(data["skipped"])
        self.assertFalse(self.posts)
        with patch.object(h, "api", return_value=[self.item]):
            self.assertFalse(h.collect("pulls", h.now()))


if __name__ == "__main__":
    unittest.main()
