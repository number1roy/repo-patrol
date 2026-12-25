"""Offline regressions for the repository hourly triage rules."""

import unittest
from datetime import datetime, timedelta

import hourly


class HourlyRules(unittest.TestCase):
    def test_delayed_run_rounds_down_across_midnight(self):
        now = datetime.fromisoformat("2026-12-31T16:14:59.900000+00:00")
        self.assertEqual(hourly.hour_end(now).isoformat(), "2027-01-01T00:00:00+08:00")

    def test_hour_boundary_belongs_to_exactly_one_window(self):
        mid = datetime.fromisoformat("2027-01-01T00:00:00+08:00")
        hour = timedelta(hours=1)
        for created, expected in [
            ("2026-12-31T23:00:00+08:00", (True, False)),
            ("2026-12-31T23:59:59.999999+08:00", (True, False)),
            ("2027-01-01T00:00:00+08:00", (False, True)),
            ("2026-12-31T16:00:00Z", (False, True)),
            ("2027-01-01T01:00:00+08:00", (False, False)),
        ]:
            with self.subTest(created=created):
                previous = hourly.in_window(created, mid - hour, mid)
                current = hourly.in_window(created, mid, mid + hour)
                self.assertEqual((previous, current), expected)

    def test_issue_reply_exceptions(self):
        issue = {"title": "worker task failed", "issue_type": "Bug-Report", "body": "", "labels": []}
        for fields, expected in [
            ({}, None),
            ({"title": "[RFC] Proposal"}, "rfc"),
            ({"title": "[Task]: Update docs"}, "kind/task"),
            ({"issue_type_detail": {"title": "任务"}}, "kind/task"),
            ({"labels": [{"name": "rfc"}]}, "rfc"),
            ({"labels": [{"name": "kind/task"}]}, "kind/task"),
        ]:
            with self.subTest(fields=fields):
                self.assertEqual(hourly.special(issue | fields), expected)

    def test_pr_eligibility(self):
        pr = {
            "number": 1215, "head": {"sha": "a" * 40}, "state": "open",
            "draft": False, "title": "Update docs", "merged_at": None, "labels": [],
        }
        approved, lgtm = {"name": "approved"}, {"name": "lgtm"}
        for fields in [
            {}, {"state": "OPEN"}, {"state": "ready"}, {"state": "READY"},
            {"labels": [approved]}, {"labels": [lgtm]},
        ]:
            with self.subTest(eligible=fields):
                self.assertIsNone(hourly.skip_reason(pr | fields))
        for fields in [
            {"draft": True}, {"title": "WIP: test"}, {"state": "closed"},
            {"state": "merged"}, {"merged_at": "2026-12-21T10:00:00+08:00"},
            {"state": "unknown"}, {"labels": [approved, lgtm]},
        ]:
            with self.subTest(skipped=fields):
                self.assertTrue(hourly.skip_reason(pr | fields))


if __name__ == "__main__":
    unittest.main()
