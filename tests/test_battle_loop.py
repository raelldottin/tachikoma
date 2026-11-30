"""--battle-loops and --battle-interval: run the end-to-end battle flow several times in one run.py run.

The battle flow itself (Client.runBattleEndToEnd) is unchanged and covered in tests/test_battle_flow.py; these tests
pin how run.main() repeats it. No network: the client is a recording fake and time.sleep is patched.
"""

import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import MagicMock, call, patch

from tests.test_runtime_guards import RUN_MAIN_STEPS, recording_client, run_main


def battle_client(outcomes=(True,)):
    """A recording client whose runBattleEndToEnd returns (or raises) each outcome in turn, then True."""
    client = recording_client()
    queue = list(outcomes)
    calls = []

    def battle(*args, **kwargs):
        calls.append((args, kwargs))
        client.step_calls.append("runBattleEndToEnd")
        outcome = queue.pop(0) if queue else True
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    client.runBattleEndToEnd = MagicMock(side_effect=battle)
    return client


def run_with_sleep(client, *flags):
    sleep = MagicMock()
    with patch("run.time.sleep", sleep):
        code = run_main(client, ("run.py", *flags))
    return code, sleep


def parser_error(*flags):
    """Run run.main() with flags it must refuse; sleep is patched so a wrongly accepted flag fails fast."""
    stderr = io.StringIO()
    with redirect_stderr(stderr), patch("run.time.sleep"):
        code = run_main(recording_client(), ("run.py", *flags))
    return code, stderr.getvalue()


class BattleLoopTests(unittest.TestCase):
    def test_run_battle_alone_still_battles_exactly_once_without_sleeping(self):
        client = battle_client()
        code, sleep = run_with_sleep(client, "--run-battle")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 1)
        sleep.assert_not_called()

    def test_battle_loops_runs_the_flow_that_many_times_with_the_default_interval_between(self):
        client = battle_client((True, True, True))
        code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "3")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(60), call(60)])

    def test_battle_interval_sets_the_pause_between_battles(self):
        client = battle_client((True, True))
        code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "2", "--battle-interval", "5")
        self.assertEqual(code, 0)
        self.assertEqual(client.step_calls[:2], ["runBattleEndToEnd"] * 2)
        self.assertEqual(sleep.call_args_list, [call(5)])

    def test_zero_interval_does_not_sleep(self):
        client = battle_client((True, True))
        code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "2", "--battle-interval", "0")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 2)
        sleep.assert_not_called()

    def test_each_battle_uses_the_default_flow_arguments(self):
        client = battle_client((True, True))
        code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "2")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_args_list, [call(), call()])

    def test_a_battle_that_returns_false_stops_the_loop_without_failing_the_run(self):
        client = battle_client((True, False, True))
        with self.assertLogs(level="INFO") as logs:
            code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "3")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 2)
        self.assertEqual(sleep.call_args_list, [call(60)])
        self.assertTrue(any("Stopping the battle loop after battle 2 of 3" in line for line in logs.output))

    def test_a_first_battle_that_returns_false_never_sleeps(self):
        client = battle_client((False,))
        code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "5")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 1)
        sleep.assert_not_called()

    def test_a_battle_that_raises_stops_the_loop_and_fails_the_run_but_later_steps_still_run(self):
        client = battle_client((True, RuntimeError("boom accessToken=abc123")))
        with self.assertLogs(level="INFO") as logs:
            code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "4")
        self.assertEqual(code, 1)
        self.assertEqual(client.runBattleEndToEnd.call_count, 2)
        self.assertEqual(client.step_calls[2:], list(RUN_MAIN_STEPS))
        self.assertFalse(any("abc123" in line for line in logs.output))

    def test_each_battle_is_logged_with_its_number(self):
        client = battle_client((True, True))
        with self.assertLogs(level="INFO") as logs:
            run_with_sleep(client, "--run-battle", "--battle-loops", "2")
        self.assertTrue(any("Battle 1 of 2" in line for line in logs.output))
        self.assertTrue(any("Battle 2 of 2" in line for line in logs.output))

    def test_the_daily_steps_run_once_after_the_whole_loop(self):
        client = battle_client((True, True, True))
        run_with_sleep(client, "--run-battle", "--battle-loops", "3")
        self.assertEqual(client.step_calls, ["runBattleEndToEnd"] * 3 + list(RUN_MAIN_STEPS))

    def test_the_largest_allowed_values_are_accepted(self):
        client = battle_client()
        code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "100", "--battle-interval", "3600")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 100)
        self.assertEqual(sleep.call_count, 99)
        self.assertEqual(sleep.call_args, call(3600))


class UnlimitedBattleLoopTests(unittest.TestCase):
    def test_unlimited_battles_until_a_battle_does_not_run(self):
        client = battle_client((True,) * 7 + (False,))
        code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "unlimited")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 8)
        self.assertEqual(sleep.call_args_list, [call(60)] * 7)
        self.assertEqual(client.step_calls, ["runBattleEndToEnd"] * 8 + list(RUN_MAIN_STEPS))

    def test_unlimited_goes_past_the_numeric_cap(self):
        client = battle_client((True,) * 150 + (False,))
        code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "unlimited", "--battle-interval", "0")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 151)

    def test_unlimited_stops_and_fails_the_run_when_a_battle_raises(self):
        client = battle_client((True, True, RuntimeError("boom")))
        with self.assertLogs(level="INFO"):
            code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "unlimited")
        self.assertEqual(code, 1)
        self.assertEqual(client.runBattleEndToEnd.call_count, 3)
        self.assertEqual(client.step_calls[3:], list(RUN_MAIN_STEPS))

    def test_unlimited_battles_are_logged_without_a_total(self):
        client = battle_client((True, True, False))
        with self.assertLogs(level="INFO") as logs:
            code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "unlimited")
        self.assertEqual(code, 0)
        self.assertTrue(any("Battle 3 (unlimited loop)" in line for line in logs.output))
        self.assertFalse(any(" of inf" in line or "of unlimited" in line for line in logs.output))

    def test_ctrl_c_during_a_battle_ends_the_loop_without_failing_and_the_daily_steps_still_run(self):
        client = battle_client((True, True, KeyboardInterrupt()))
        with self.assertLogs(level="INFO") as logs:
            code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "unlimited")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 3)
        self.assertEqual(client.step_calls[3:], list(RUN_MAIN_STEPS))
        self.assertTrue(any("Battle loop stopped by the user after 2 completed battle(s)" in line
                            for line in logs.output))

    def test_ctrl_c_during_the_pause_ends_the_loop_before_the_next_battle(self):
        client = battle_client((True, True, True))
        sleep = MagicMock(side_effect=[None, KeyboardInterrupt()])
        with self.assertLogs(level="INFO") as logs, patch("run.time.sleep", sleep):
            code = run_main(client, ("run.py", "--run-battle", "--battle-loops", "unlimited"))
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 2)
        self.assertEqual(client.step_calls, ["runBattleEndToEnd"] * 2 + list(RUN_MAIN_STEPS))
        self.assertTrue(any("Battle loop stopped by the user after 2 completed battle(s)" in line
                            for line in logs.output))

    def test_ctrl_c_also_ends_a_numbered_loop(self):
        client = battle_client((True, KeyboardInterrupt()))
        with self.assertLogs(level="INFO"):
            code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "5")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 2)
        self.assertEqual(client.step_calls[2:], list(RUN_MAIN_STEPS))

    def test_only_the_exact_word_unlimited_is_accepted(self):
        for value in ("Unlimited", "unlimit", "infinite", "inf", "unlimited "):
            with self.subTest(value=value):
                code, stderr = parser_error("--run-battle", "--battle-loops", value)
                self.assertEqual(code, 2)
                self.assertIn("argument --battle-loops:", stderr)


class BattleLoopArgumentTests(unittest.TestCase):
    def test_loop_flags_need_run_battle(self):
        for flags in (("--battle-loops", "2"), ("--battle-interval", "5")):
            with self.subTest(flags=flags):
                code, stderr = parser_error(*flags)
                self.assertEqual(code, 2)
                self.assertIn(f"{flags[0]} needs --run-battle", stderr)

    def test_battle_loops_must_be_between_1_and_100(self):
        for value in ("0", "-1", "101", "two"):
            with self.subTest(value=value):
                code, stderr = parser_error("--run-battle", "--battle-loops", value)
                self.assertEqual(code, 2)
                self.assertIn("argument --battle-loops:", stderr)

    def test_battle_interval_must_be_between_0_and_3600_seconds(self):
        for value in ("-1", "3601", "1.5", "soon"):
            with self.subTest(value=value):
                code, stderr = parser_error("--run-battle", "--battle-loops", "2", "--battle-interval", value)
                self.assertEqual(code, 2)
                self.assertIn("argument --battle-interval:", stderr)

    def test_a_rejected_flag_sends_no_battle(self):
        client = battle_client()
        with redirect_stderr(io.StringIO()):
            code = run_main(client, ("run.py", "--run-battle", "--battle-loops", "0"))
        self.assertEqual(code, 2)
        self.assertEqual(client.step_calls, [])
        client.runBattleEndToEnd.assert_not_called()
        client.login.assert_not_called()

    def test_loop_flags_are_refused_with_fleet_commands(self):
        code, stderr = parser_error("--crew-plan", "--registry", "x.json", "--battle-loops", "2")
        self.assertEqual(code, 2)
        self.assertIn("--crew-plan cannot be combined with --battle-loops", stderr)


if __name__ == "__main__":
    unittest.main()
