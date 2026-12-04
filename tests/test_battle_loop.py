"""--battle-loops and --battle-interval: run the end-to-end battle flow several times in one run.py run.

The battle flow itself (Client.runBattleEndToEnd: trophy read, rearm, CreateBattle9, AcceptBattle5, a 300 s wait with
heartbeats, FinaliseBattle15, trophy read) is covered in tests/test_battle_flow.py; these tests pin how run.main()
repeats it, and that the loop stops when a battle drops trophies or its trophies cannot be read afterwards. No network
and no real waiting: the client is a recording fake (or a real Client with every step scripted) and sleeps are patched.
"""

import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import MagicMock, call, patch

import run
from tests.test_battle_flow import BattleScript, battle_test_client
from tests.test_runtime_guards import RUN_MAIN_STEPS, recording_client, run_main


def battle_client(outcomes=(True,), trophies=()):
    """A recording client whose runBattleEndToEnd returns (or raises) each outcome in turn, then True.

    Each battle that returns sets client.lastBattleTrophies to the next (before, after) pair in ``trophies``, else to
    (1000, 1000): no change, so the loop carries on.
    """
    client = recording_client()
    queue = list(outcomes)
    trophy_queue = list(trophies)
    calls = []

    def battle(*args, **kwargs):
        calls.append((args, kwargs))
        client.step_calls.append("runBattleEndToEnd")
        outcome = queue.pop(0) if queue else True
        if isinstance(outcome, BaseException):
            raise outcome
        client.lastBattleTrophies = trophy_queue.pop(0) if trophy_queue else (1000, 1000)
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
        # The False after the Ctrl+C is never reached when the loop stops; a loop that swallowed the Ctrl+C and went on
        # would reach it and stop there (call_count 4) instead of battling forever and hanging the suite.
        client = battle_client((True, True, KeyboardInterrupt(), False))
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


class TrophyStopTests(unittest.TestCase):
    """The loop stops (without failing the run) when a battle drops trophies or its trophies cannot be read after."""

    def test_trophy_drop_stops_a_five_battle_loop_after_battle_one_without_failing_the_run(self):
        client = battle_client(trophies=[(1000, 990)])
        with self.assertLogs(level="INFO") as logs:
            code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "5")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 1)
        self.assertEqual(client.step_calls, ["runBattleEndToEnd"] + list(RUN_MAIN_STEPS))
        sleep.assert_not_called()
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertTrue(any("Trophies dropped from 1000 to 990 in battle 1" in line for line in warnings), warnings)
        self.assertTrue(any("Stopping the battle loop after battle 1 of 5: trophies dropped from 1000 to 990" in line
                            for line in warnings), warnings)

    def test_trophy_drop_stops_an_unlimited_loop(self):
        # The fourth battle returns False, so a loop that ignored the drop would still end (at 4) instead of hanging.
        client = battle_client((True, True, True, False), trophies=[(1000, 1000), (1000, 1001), (1001, 995)])
        with self.assertLogs(level="INFO") as logs:
            code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "unlimited")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(60), call(60)])
        self.assertTrue(any("Trophies dropped from 1001 to 995 in battle 3" in line for line in logs.output))
        self.assertTrue(any("Stopping the battle loop after battle 3: trophies dropped" in line for line in logs.output))

    def test_unreadable_trophies_after_a_battle_stop_the_loop_without_failing_the_run(self):
        for pair in ((1000, None), (None, None), None, "garbage", (1000, True)):
            with self.subTest(pair=pair):
                client = battle_client(trophies=[pair])
                with self.assertLogs(level="INFO") as logs:
                    code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "4")
                self.assertEqual(code, 0)
                self.assertEqual(client.runBattleEndToEnd.call_count, 1)
                sleep.assert_not_called()
                self.assertTrue(any(line.startswith("WARNING") and "Could not read the trophies after battle 1" in line
                                    for line in logs.output))

    def test_equal_or_higher_trophies_keep_the_loop_going(self):
        client = battle_client(trophies=[(1000, 1000), (1000, 1012), (1012, 1012)])
        with self.assertLogs(level="INFO") as logs:
            code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "3")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(60), call(60)])
        self.assertFalse(any("Trophies dropped" in line or "Stopping the battle loop" in line for line in logs.output))

    def test_run_battle_alone_logs_a_trophy_drop_and_does_not_fail(self):
        client = battle_client(trophies=[(1000, 990)])
        with self.assertLogs(level="INFO") as logs:
            code, sleep = run_with_sleep(client, "--run-battle")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 1)
        sleep.assert_not_called()
        self.assertTrue(any("Trophies dropped from 1000 to 990 in battle 1" in line for line in logs.output))
        self.assertFalse(any("Stopping the battle loop" in line for line in logs.output))

    def test_a_battle_that_did_not_complete_is_logged_as_such(self):
        client = battle_client((False,))
        with self.assertLogs(level="INFO") as logs:
            code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "2")
        self.assertEqual(code, 0)
        self.assertTrue(any("The battle did not complete; not marking run as failed" in line for line in logs.output))
        self.assertTrue(any("Stopping the battle loop after battle 1 of 2: the battle did not complete" in line
                            for line in logs.output), logs.output)
        self.assertFalse(any("did not run" in line for line in logs.output))  # it may have run (Finalise failed)
        self.assertFalse(any("all steps failed" in line for line in logs.output))

    def test_a_trophy_drop_is_reported_even_when_the_battle_did_not_complete(self):
        # FinaliseBattle15 failed after an accepted battle: False, yet the battle may have counted and cost trophies.
        client = battle_client((False,), trophies=[(1000, 990)])
        with self.assertLogs(level="INFO") as logs:
            code, sleep = run_with_sleep(client, "--run-battle", "--battle-loops", "3")
        self.assertEqual(code, 0)
        self.assertEqual(client.runBattleEndToEnd.call_count, 1)
        sleep.assert_not_called()
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertTrue(any("Trophies dropped from 1000 to 990 in battle 1" in line for line in warnings), warnings)
        self.assertTrue(any("Stopping the battle loop after battle 1 of 3: the battle did not complete" in line
                            for line in logs.output), logs.output)

    def test_a_battle_that_did_not_complete_with_unread_trophies_after_logs_no_trophy_warning(self):
        # A battle skipped before it ran (ship HP below 100%, rearm refused...) never reads the trophies after it.
        for pair in ((1000, None), (None, None), (1000, 1000), (1000, 1010)):
            with self.subTest(pair=pair):
                client = battle_client((False,), trophies=[pair])
                with self.assertLogs(level="INFO") as logs:
                    code, _ = run_with_sleep(client, "--run-battle", "--battle-loops", "3")
                self.assertEqual(code, 0)
                self.assertEqual(client.runBattleEndToEnd.call_count, 1)
                self.assertFalse(any("Trophies dropped" in line or "Could not read the trophies" in line
                                     for line in logs.output), logs.output)

    def test_a_failed_finalise_that_dropped_trophies_is_reported_by_the_real_flow(self):
        client = battle_test_client()
        script = BattleScript(client, trophies=(1000, 990), finalise=False)
        with script.patched(patch_time=True), self.assertLogs(level="INFO") as logs:
            failed = run.run_battle_loop(client, 3, 0)
        self.assertIs(failed, False)
        self.assertEqual(script.names().count("createBattle9"), 1)
        self.assertEqual(script.names().count("finaliseBattle15"), 1)
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertTrue(any("Trophies dropped from 1000 to 990 in battle 1" in line for line in warnings), warnings)

    def test_ctrl_c_during_the_finalise_wait_ends_the_loop_without_finalising_or_failing_the_run(self):
        client = battle_test_client()
        script = BattleScript(client, interrupt_on_sleep={1})
        with script.patched(patch_time=True), self.assertLogs(level="INFO") as logs:
            failed = run.run_battle_loop(client, 5, 0)
        self.assertIs(failed, False)
        self.assertNotIn("finaliseBattle15", script.names())
        self.assertEqual(script.names().count("acceptBattle5"), 1)
        script.mocks["finaliseBattle15"].assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("left unfinalised", text)
        self.assertIn("Battle loop stopped by the user after 0 completed battle(s)", text)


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
