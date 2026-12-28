import unittest
from unittest.mock import Mock, call, patch

from tools.kaspi_fast_dumping_session import KaspiMerchantSession


TIMEOUT = {"ok": False, "error": "ConnectTimeout: timed out"}
AUTHORIZED = {"ok": True, "status_code": 200}


class MerchantSessionProbeTests(unittest.TestCase):
    def setUp(self):
        self.session = KaspiMerchantSession(
            merchant_uid="merchant",
            email="",
            password="",
            load_sid=Mock(return_value="cached"),
            save_sid=Mock(),
        )
        self.session.refresh_sid = Mock(return_value="fresh")
        self.session.probe = Mock()
        sleep = patch("tools.kaspi_fast_dumping_session.time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_fresh_sid_survives_connect_timeout(self):
        self.session.probe.side_effect = [
            {"ok": False, "status_code": 401},
            TIMEOUT,
            AUTHORIZED,
        ]

        self.assertEqual(self.session.ensure_valid_sid(), ("fresh", True))
        self.session.refresh_sid.assert_called_once_with()
        self.session.probe.assert_has_calls([call("cached"), call("fresh"), call("fresh")])
        self.session.save_sid.assert_called_once_with("fresh")

    def test_cached_sid_survives_gateway_error_without_login(self):
        self.session.probe.side_effect = [{"ok": False, "status_code": 503}, AUTHORIZED]

        self.assertEqual(self.session.ensure_valid_sid(), ("cached", False))
        self.session.refresh_sid.assert_not_called()
        self.session.save_sid.assert_not_called()

    def test_persistent_timeout_does_not_save_unverified_sid(self):
        self.session.probe.return_value = TIMEOUT

        with self.assertRaisesRegex(RuntimeError, "Не удалось проверить новую сессию Kaspi"):
            self.session.ensure_valid_sid(force_refresh=True)

        self.assertEqual(self.session.probe.call_args_list, [call("fresh")] * 3)
        self.assertEqual(self.sleep.call_args_list, [call(1.0), call(2.0)])
        self.session.refresh_sid.assert_called_once_with()
        self.session.save_sid.assert_not_called()

    def test_fresh_sid_auth_rejection_is_reported_without_retries(self):
        self.session.probe.return_value = {"ok": False, "status_code": 403}

        with self.assertRaisesRegex(RuntimeError, "Kaspi отклонил новую сессию: HTTP 403"):
            self.session.ensure_valid_sid(force_refresh=True)

        self.session.probe.assert_called_once_with("fresh")
        self.sleep.assert_not_called()
        self.session.save_sid.assert_not_called()
