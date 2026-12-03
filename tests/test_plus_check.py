import unittest
from unittest.mock import patch

from webui import plus_check


class _Response:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class _Session:
    def __init__(self, account_response, coupon_response=None):
        self.account_response = account_response
        self.coupon_response = coupon_response

    def get(self, url, **_kwargs):
        if url == plus_check.ACCOUNTS_URL:
            return self.account_response
        return self.coupon_response

    def close(self):
        return None


class PlusCheckTest(unittest.TestCase):
    def test_active_plus_is_detected_without_coupon_request(self):
        payload = {
            "accounts": {
                "default": {
                    "account": {
                        "plan_type": "plus",
                        "is_deactivated": False,
                    },
                    "entitlement": {"has_active_subscription": True},
                }
            }
        }
        with patch.object(
            plus_check,
            "create_http_session",
            return_value=_Session(_Response(200, payload)),
        ):
            result = plus_check.check_plus_eligibility("header.payload.sig")

        self.assertTrue(result["plus"])
        self.assertEqual(result["status"], "plus_active")

    def test_eligible_coupon_is_detected(self):
        payload = {
            "accounts": {
                "default": {
                    "account": {
                        "plan_type": "free",
                        "is_deactivated": False,
                    },
                    "entitlement": {},
                }
            }
        }
        coupon = {
            "state": "eligible",
            "coupon": "plus-1-month-free",
            "redemption": {"redeemed": False},
        }
        with patch.object(
            plus_check,
            "create_http_session",
            return_value=_Session(
                _Response(200, payload),
                _Response(200, coupon),
            ),
        ):
            result = plus_check.check_plus_eligibility("header.payload.sig")

        self.assertTrue(result["plus"])
        self.assertEqual(result["status"], "plus_eligible")

    def test_revoked_token_is_reported(self):
        with patch.object(
            plus_check,
            "create_http_session",
            return_value=_Session(_Response(401, {"code": "token_revoked"})),
        ):
            result = plus_check.check_plus_eligibility("header.payload.sig")

        self.assertFalse(result["plus"])
        self.assertEqual(result["status"], "token_invalid")


if __name__ == "__main__":
    unittest.main()
