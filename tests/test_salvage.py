import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from webui import db, salvage
from webui.app import app


class SalvageTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.environ["NEXUSFLOW_DB_PATH"] = str(Path(self.temp.name) / "test.db")
        db.DB_PATH = Path(self.temp.name) / "test.db"
        db.init_db()

    def tearDown(self):
        self.temp.cleanup()
        os.environ.pop("NEXUSFLOW_DB_PATH", None)

    def test_only_conclusive_failures_are_deleted(self):
        for email in (
            "recovered@example.com",
            "dead@example.com",
            "retry@example.com",
            "active@example.com",
        ):
            db.save_registered({
                "email": email,
                "workflow_scope": "integration",
                "access_token": "at",
                "plus_check": {"status": "token_invalid"},
            })

        outcomes = {
            "recovered@example.com": {"ok": True, "kind": "refresh_token"},
            "dead@example.com": {
                "ok": False,
                "kind": "missing_credentials",
            },
            "retry@example.com": {"ok": False, "kind": "network"},
            "active@example.com": {"ok": False, "kind": "auth_failed"},
        }

        def fake_salvage(row, active_aliases, _cfg, _proxy):
            email = row["email"]
            self.assertIn("active@example.com", active_aliases)
            return email, outcomes[email]

        payload = {
            "status": "running",
            "stage": "starting",
            "started_at": 1,
            "total": 0,
            "processed": 0,
            "recovered": 0,
            "recoverable_failed": 0,
            "deleted": 0,
            "kept_for_retry": 0,
            "delete_unrecoverable": True,
            "workers": 2,
            "proxy": False,
            "error": "",
        }
        with (
            patch.object(salvage, "_backup_database", return_value="backup.db"),
            patch.object(
                salvage.integration,
                "list_icloud_aliases",
                return_value={
                    "aliases": [{
                        "email": "active@example.com",
                        "active": True,
                    }],
                },
            ),
            patch.object(salvage, "_salvage_one", side_effect=fake_salvage),
        ):
            salvage._run(payload, proxy="", limit=4)

        self.assertEqual(payload["recovered"], 1)
        self.assertEqual(payload["deleted"], 1)
        self.assertEqual(payload["kept_for_retry"], 1)
        self.assertIsNone(db.get_registered("dead@example.com"))
        self.assertIsNotNone(db.get_registered("recovered@example.com"))
        self.assertIsNotNone(db.get_registered("retry@example.com"))
        self.assertIsNotNone(db.get_registered("active@example.com"))

    def test_salvage_endpoint_accepts_json_body(self):
        client = TestClient(app)
        with patch.object(
            salvage,
            "start",
            return_value={"status": "running", "total": 0},
        ) as start:
            response = client.post(
                "/api/registered/salvage_invalid",
                json={
                    "delete_unrecoverable": False,
                    "workers": 2,
                    "proxy": "",
                    "limit": 5,
                },
            )

        self.assertEqual(response.status_code, 200, response.text)
        start.assert_called_once_with(
            delete_unrecoverable=False,
            workers=2,
            proxy="",
            limit=5,
        )


if __name__ == "__main__":
    unittest.main()
