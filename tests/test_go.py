import unittest
from unittest.mock import patch

from pilot.go import ROOT, confirm_go
from pilot.model import Usage
from pilot.transport import ReviewError

FLASH = "deepseek-v4.1-flash"


def catalog(name=FLASH, **overrides):
    return {"data": [{"id": name, "go": {"training": False, "zdr": True, **overrides}}]}


def meters():
    return {
        "usage": {key: {"status": "ok", "percent": 20} for key in ("rolling", "weekly", "monthly")}
    }


class GoTests(unittest.TestCase):
    def test_authenticated_meter_and_public_catalog_receive_no_pr_content(self):
        with patch("pilot.go.send", side_effect=[catalog(), meters()]) as send:
            confirm_go(FLASH, "key", "session")
            for call, route in zip(send.call_args_list, ["models", "usage"], strict=True):
                method, url, headers = call.args
                self.assertEqual((method, url), ("GET", ROOT + "/v1/" + route))
                self.assertEqual(headers["x-opencode-session"], "session")
                self.assertEqual(
                    headers.get("Authorization"), "Bearer key" if route == "usage" else None
                )

    def test_catalog_policy_and_limits_must_be_confirmed(self):
        with patch("pilot.go.send") as send:
            for bad in [
                catalog(training=True),
                catalog(zdr=False),
                catalog(zdr="true"),
                catalog("other"),
                {},
                {"data": []},
            ]:
                send.side_effect = [bad]
                with self.assertRaises(ReviewError):
                    confirm_go(FLASH, "key", "session")
            for window in meters()["usage"]:
                bad = meters()
                bad["usage"][window]["status"] = "rate-limited"
                send.side_effect = [catalog(), bad]
                with self.assertRaisesRegex(ReviewError, window):
                    confirm_go(FLASH, "key", "session")
            send.side_effect = [catalog(), {"usage": {}}]
            with self.assertRaises(ReviewError):
                confirm_go(FLASH, "key", "session")
            send.side_effect = [catalog("muse-ember-1.1", zdr=False), meters()]
            confirm_go("muse-ember-1.1", "key", "session")

    def test_do_not_count_estimates_or_unreported_costs_as_zero(self):
        usage = Usage()
        for data in [
            {},
            {"cost": True},
            {"cost": "secret"},
            {"cost": 1, "opencode": {"estimated": True}},
            {"cost": float("inf")},
        ]:
            usage.record({"usage": data}, "go")
        self.assertNotIn("USD", usage.summary())
        usage.record({"usage": {"cost": 0, "opencode": {"allowance": 0.00123}}}, "go")
        self.assertIn("balance cost for 1 · USD 0.00000000", usage.summary())
        self.assertIn("allowance for 1 · USD 0.00123000", usage.summary())
