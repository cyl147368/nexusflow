import json
import unittest
from unittest.mock import patch

from webui import external_tokens


class ExternalTokensTest(unittest.TestCase):
    def test_parses_session_token_and_export_format(self):
        records, errors = external_tokens.parse_external_inputs(
            "alice@example.com----session-a\n"
        )

        self.assertEqual(errors, [])
        self.assertEqual(records[0]["email"], "alice@example.com")
        self.assertEqual(records[0]["session_token"], "session-a")
        self.assertEqual(
            records[0]["cookie_header"],
            "__Secure-next-auth.session-token=session-a",
        )

    def test_combines_chunked_session_token(self):
        records, errors = external_tokens.parse_external_inputs(
            "alice@example.com----chunk-a----chunk-b\n"
        )

        self.assertEqual(errors, [])
        self.assertEqual(records[0]["session_token"], "chunk-achunk-b")
        self.assertIn(
            "__Secure-next-auth.session-token.0=chunk-a",
            records[0]["cookie_header"],
        )
        self.assertIn(
            "__Secure-next-auth.session-token.1=chunk-b",
            records[0]["cookie_header"],
        )

    def test_parses_cookie_header(self):
        records, errors = external_tokens.parse_external_inputs(
            "alice@example.com----Cookie: oai-did=device; "
            "__Secure-next-auth.session-token=session-value\n"
        )

        self.assertEqual(errors, [])
        self.assertEqual(records[0]["source"], "cookie_header")
        self.assertEqual(records[0]["session_token"], "session-value")

    def test_parses_playwright_storage_state_json(self):
        payload = {
            "cookies": [
                {
                    "name": "oai-did",
                    "value": "device",
                    "domain": ".chatgpt.com",
                },
                {
                    "name": "__Secure-next-auth.session-token",
                    "value": "json-session",
                    "domain": ".chatgpt.com",
                },
            ],
            "origins": [],
        }
        records, errors = external_tokens.parse_external_inputs(
            "alice@example.com----" + json.dumps(payload)
        )

        self.assertEqual(errors, [])
        self.assertEqual(records[0]["session_token"], "json-session")
        self.assertIn("oai-did=device", records[0]["cookie_header"])

    def test_batch_refresh_exports_only_successful_rows(self):
        def fake_refresh(cookie_header, _proxy):
            if "good" in cookie_header:
                return {
                    "ok": True,
                    "access_token": "new-at",
                    "session_token": "new-st",
                    "method": "browser_cookie",
                }
            return {
                "ok": False,
                "status": 401,
                "error": "HTTP 401",
            }

        with (
            patch.object(
                external_tokens.token_refresh,
                "refresh_with_cookie_header",
                side_effect=fake_refresh,
            ),
            patch.object(
                external_tokens.token_refresh,
                "validate_access_token",
                return_value={"ok": True, "status": 200},
            ),
        ):
            result = external_tokens.refresh_external_inputs(
                "good@example.com----good\n"
                "bad@example.com----bad\n",
                workers=2,
                retries=0,
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["success"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["text"], "good@example.com----new-at----new-st")


if __name__ == "__main__":
    unittest.main()
