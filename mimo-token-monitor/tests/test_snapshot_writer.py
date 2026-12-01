import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from snapshot_writer import write_snapshot


class SnapshotWriterTests(unittest.TestCase):
    def test_official_quota_uses_existing_hud_schema_at_configured_path(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "hud" / "mimo-snapshot.json"
            self.assertTrue(write_snapshot(
                str(path), plan_code="pro", plan_used=1_500_000,
                plan_total=10_000_000, daily_used=0,
            ))
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(datetime.fromisoformat(snapshot.pop("updated_at")).utcoffset(), timedelta(0))
            self.assertEqual(snapshot, {
                "plan_name": "pro", "used_percentage": 15,
                "used_amount": "1.5M", "total_amount": "10.0M", "daily_used": "0",
                "balance": None, "balance_currency": None, "expires_at": None,
                "error": None,
            })

    def test_quota_failure_then_recovery_overwrites_same_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mimo-snapshot.json"
            self.assertTrue(write_snapshot(
                str(path), plan_code=None, plan_used=None, plan_total=None,
                daily_used=None, error="HTTP 401",
            ))
            failure = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(failure["error"], "HTTP 401")
            for key in ("plan_name", "used_percentage", "used_amount", "total_amount", "daily_used", "balance"):
                self.assertIsNone(failure[key])

            self.assertTrue(write_snapshot(
                str(path), plan_code="pro", plan_used=0, plan_total=10_000_000,
                daily_used=0, expiry_date="2028-02-01",
            ))
            recovery = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsNone(recovery["error"])
            self.assertEqual(recovery["used_percentage"], 0)
            self.assertEqual(recovery["used_amount"], "0")
            self.assertEqual(recovery["expires_at"], "2028-02-01")
            self.assertEqual(list(path.parent.iterdir()), [path])
