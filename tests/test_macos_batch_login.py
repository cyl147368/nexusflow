import tempfile
import unittest
from pathlib import Path

from scripts import macos_chrome152_at


class MacOSBatchLoginTest(unittest.TestCase):
    def test_parses_webui_account_export(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "accounts.txt"
            path.write_text(
                "alice@example.com----pw----JBSWY3DPEHPK3PXP----"
                "https://mail.example/a\n"
                "bob@example.com----pw2----\n",
                encoding="utf-8",
            )

            accounts, errors = macos_chrome152_at.parse_accounts(path)

        self.assertEqual(errors, [])
        self.assertEqual(accounts[0].email, "alice@example.com")
        self.assertEqual(accounts[0].password, "pw")
        self.assertEqual(accounts[0].totp_secret, "JBSWY3DPEHPK3PXP")
        self.assertEqual(
            accounts[0].relay_url,
            "https://mail.example/a",
        )
        self.assertEqual(accounts[1].email, "bob@example.com")
        self.assertEqual(accounts[1].totp_secret, "")
        self.assertEqual(accounts[1].relay_url, "")

    def test_resume_skips_existing_success(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "result.txt"
            output.write_text(
                "alice@example.com----"
                "at-value-at-least-20-chars----st\n",
                encoding="utf-8",
            )

            rows = macos_chrome152_at.load_successful(output)

        self.assertIn("alice@example.com", rows)
        self.assertEqual(
            rows["alice@example.com"],
            ("at-value-at-least-20-chars", "st"),
        )


if __name__ == "__main__":
    unittest.main()
