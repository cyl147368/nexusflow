import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_plus_and_results_files_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            results_path = Path(directory) / "results.txt"
            plus_path = Path(directory) / "plus.txt"
            rows = {
                "plus@example.com": (
                    "plus_eligible",
                    "可领Plus试用",
                    "at-plus",
                    "st-plus",
                ),
                "free@example.com": (
                    "free",
                    "Free",
                    "at-free",
                    "st-free",
                ),
            }

            macos_chrome152_at.write_results(results_path, rows)
            macos_chrome152_at.write_plus(plus_path, rows)
            loaded = macos_chrome152_at.load_results(results_path)
            plus_text = plus_path.read_text(encoding="utf-8")

        self.assertEqual(loaded["plus@example.com"], rows["plus@example.com"])
        self.assertIn("plus@example.com", plus_text)
        self.assertNotIn("free@example.com", plus_text)

    def test_explicit_chrome_152_is_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            chrome = Path(directory) / "Google Chrome for Testing"
            chrome.write_text("", encoding="utf-8")
            with patch.object(
                macos_chrome152_at,
                "chrome_version",
                return_value="Google Chrome for Testing 152.0.7977.82",
            ):
                selected, version = macos_chrome152_at.find_chrome(
                    152,
                    str(chrome),
                )

        self.assertEqual(selected, chrome.resolve())
        self.assertIn("152.", version)


if __name__ == "__main__":
    unittest.main()
