"""Offline regression coverage for the SPEC-07 DeviceLogin17 throttle."""

import datetime
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from requests import Response

from sdk.client import Client
from sdk.device import Device
from sdk.fleet.factory import Credentials, EnvironmentAccountFactory

try:
    from yaml import safe_load
except ImportError:
    safe_load = None


THROTTLED = ('<UserService><UserLogin errorMessage="Too many requests. '
             'Please wait a moment and try again."/></UserService>')
THROTTLED_BARE = ('<UserLogin errorMessage="Too many requests. '
                  'Please wait a moment and try again."/>')
SUCCESS = '<UserLogin UserId="123" accessToken="fake-token"><User Id="123"/></UserLogin>'
REFUSED = '<UserLogin errorMessage="Invalid refresh token"/>'


def reply(xml, retry_after=None):
    response = Response()
    response.status_code = 200
    response._content = xml.encode()
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


class TrialLoginCooldownTests(unittest.TestCase):
    def setUp(self):
        self.device = Device(language="en")
        self.device.key = "synthetic-device"
        self.device.refreshToken = "synthetic-refresh"
        self.client = Client(self.device, settings={"device_login_cooldown": True})
        self.now = datetime.datetime(2026, 12, 4, 5, 0, 0)
        self.session_post = self.enterContext(patch.object(self.client.session, "post"))
        self.sleep = self.enterContext(patch("sdk.client.time.sleep"))
        self.version = self.enterContext(patch.object(self.client, "getLatestVersion3"))
        self.enterContext(patch.object(self.client, "getTodayLiveOps2"))

    def test_throttle_waits_and_rebuilds_payload_before_one_retry(self):
        def post(*args, **kwargs):
            if self.session_post.call_count == 1:
                return reply(THROTTLED)
            self.sleep.assert_called_once_with(60)
            return reply(SUCCESS)

        self.session_post.side_effect = post
        after = self.now + datetime.timedelta(seconds=60)
        with patch("sdk.client.DotNet.validDateTime", side_effect=[self.now, after]):
            self.assertTrue(self.client.login())

        self.sleep.assert_called_once_with(60)
        self.assertEqual(self.session_post.call_count, 2)
        first, second = [call.kwargs["json"] for call in self.session_post.call_args_list]
        self.assertNotEqual(first["ClientDateTime"], second["ClientDateTime"])
        self.assertNotEqual(first["Checksum"], second["Checksum"])
        self.assertEqual(first["DeviceKey"], second["DeviceKey"])
        self.assertEqual(self.client.accessToken, "fake-token")

    def test_persistent_throttle_respects_server_wait_and_fails_without_third_attempt(self):
        self.session_post.side_effect = [reply(THROTTLED, "90"), reply(THROTTLED)]
        self.assertFalse(self.client.login())
        self.sleep.assert_called_once_with(90)
        self.assertEqual(self.session_post.call_count, 2)
        self.assertFalse(self.client.accessToken)
        self.version.assert_not_called()

    def test_http_date_retry_after_is_respected(self):
        self.session_post.side_effect = [
            reply(THROTTLED, "Fri, 04 Dec 2026 05:01:30 GMT"), reply(SUCCESS),
        ]
        with patch("sdk.client.datetime.datetime", wraps=datetime.datetime) as clock:
            clock.now.return_value = self.now.replace(tzinfo=datetime.timezone.utc)
            self.assertTrue(self.client.login())
        self.sleep.assert_called_once_with(90)
        self.assertEqual(self.session_post.call_count, 2)

    def test_longer_server_wait_is_not_shortened_to_fit_trial(self):
        self.session_post.return_value = reply(THROTTLED, "121")
        self.assertFalse(self.client.login())
        self.sleep.assert_not_called()
        self.session_post.assert_called_once()

    def test_non_throttle_refusal_is_not_retried(self):
        self.session_post.return_value = reply(REFUSED)
        self.assertFalse(self.client.login())
        self.sleep.assert_not_called()
        self.session_post.assert_called_once()

    def test_login_without_opt_in_is_not_retried(self):
        self.client.settings.clear()
        self.session_post.return_value = reply(THROTTLED)
        self.assertFalse(self.client.login())
        self.sleep.assert_not_called()
        self.session_post.assert_called_once()

    def test_token_reload_does_not_add_cooldown(self):
        self.session_post.side_effect = [reply(SUCCESS), reply(THROTTLED)]
        self.assertTrue(self.client.login())
        self.client.quickReload()
        self.sleep.assert_not_called()
        self.assertEqual(self.session_post.call_count, 2)
        self.assertFalse(self.client.accessToken)

    def test_bare_user_login_throttle_is_retried(self):
        self.session_post.side_effect = [reply(THROTTLED_BARE), reply(SUCCESS)]
        self.assertTrue(self.client.login())
        self.sleep.assert_called_once_with(60)
        self.assertEqual(self.session_post.call_count, 2)
        self.assertEqual(self.client.accessToken, "fake-token")

    def test_retry_after_below_floor_still_waits_sixty(self):
        self.session_post.side_effect = [reply(THROTTLED, "30"), reply(SUCCESS)]
        self.assertTrue(self.client.login())
        self.sleep.assert_called_once_with(60)
        self.assertEqual(self.session_post.call_count, 2)

    def test_retry_after_cap_is_inclusive(self):
        self.session_post.side_effect = [reply(THROTTLED, "120"), reply(SUCCESS)]
        self.assertTrue(self.client.login())
        self.sleep.assert_called_once_with(120)
        self.assertEqual(self.session_post.call_count, 2)

    def test_throttle_at_final_device_login_does_not_repeat_email_authorization(self):
        self.device.refreshToken = ""
        self.client.settings["allow_email_password_login"] = True
        self.session_post.side_effect = [reply(SUCCESS), reply(THROTTLED), reply(SUCCESS)]
        authorization = reply('<UserService><UserLogin refreshToken="synthetic-refresh"/></UserService>')
        with patch.object(self.client, "request", return_value=authorization) as authorize:
            with patch.object(self.device, "refreshTokenAcquire") as store:
                self.assertTrue(self.client.login("offline@example.test", "synthetic-password"))
        authorize.assert_called_once()
        store.assert_called_once_with("synthetic-refresh")
        self.sleep.assert_called_once_with(60)
        self.assertEqual(self.session_post.call_count, 3)

    def test_initial_and_final_device_logins_share_one_retry_budget(self):
        self.device.refreshToken = ""
        self.client.settings["allow_email_password_login"] = True
        self.session_post.side_effect = [reply(THROTTLED), reply(SUCCESS), reply(THROTTLED)]
        authorization = reply('<UserService><UserLogin refreshToken="synthetic-refresh"/></UserService>')
        with patch.object(self.client, "request", return_value=authorization) as authorize:
            with patch.object(self.device, "refreshTokenAcquire"):
                self.assertFalse(self.client.login("offline@example.test", "synthetic-password"))
        authorize.assert_called_once()
        self.sleep.assert_called_once_with(60)
        self.assertEqual(self.session_post.call_count, 3)
        self.version.assert_not_called()


class TrialCooldownWiringTests(unittest.TestCase):
    @unittest.skipUnless(safe_load is not None, "PyYAML is a CI dependency")
    def test_trial_workflow_opts_in_only_for_automated_step(self):
        root = Path(os.path.abspath(__file__)).parent.parent
        with (root / ".github/workflows/live-trial-schedule.yml").open(encoding="utf-8") as file:
            workflow = safe_load(file)
        steps = workflow["jobs"]["trial"]["steps"]
        opted_in = [step["name"] for step in steps
                    if step.get("env", {}).get("TACHIKOMA_TRIAL_LOGIN_COOLDOWN") == "1"]
        self.assertEqual(opted_in, ["Automated day (baseline-v1, full mode)"])

    def test_factory_forwards_opt_in_from_supplied_environment(self):
        creds = Credentials(auth_string="synthetic")
        for env, enabled in (({}, False), ({"TACHIKOMA_TRIAL_LOGIN_COOLDOWN": "1"}, True)):
            with self.subTest(enabled=enabled):
                with patch("sdk.fleet.factory.isolate_session"), patch("sdk.device.Device") as device:
                    with patch("sdk.client.Client") as client:
                        factory = EnvironmentAccountFactory(".", client_cls=client, device_cls=device, environ=env)
                        factory._login(creds)
                        self.assertIs(client.call_args.kwargs["settings"].get("device_login_cooldown", False),
                                      enabled)
