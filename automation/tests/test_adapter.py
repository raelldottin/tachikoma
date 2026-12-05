"""Tests for the adapter layer in the automation harness."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
import unittest

import automation.tests.fake_ps  # noqa: F401  (isolates run_agent.sh from the enclosing harness)

VALID_HANDOFF = {
    "slice_id": "test-slice",
    "status": "done",
    "summary": "test",
    "files_touched": [],
    "validations_passed": [],
    "validations_failed": [],
    "proof_level": "domain-tested",
    "missing_proof_levels": ["build-tested"],
    "contract_status_changes": [],
    "residual_risks": ["No known residual risk."],
    "recommended_next_slice": "",
    "recommended_next_reason": "",
    "repo_clean_status": "clean",
    "git_mirror_status": "not-checked",
    "dirty_paths_outside_scope": [],
    "timestamp": "2024-01-01T00:00:00Z",
}


class AdapterTests(unittest.TestCase):
    """Tests for the adapter layer (run_agent.sh)."""

    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[2]
        self.script_path = self.repo_root / "automation/supervisor/run_agent.sh"
        self.assertTrue(self.script_path.exists())
        self.assertTrue(os.access(self.script_path, os.X_OK))

    def _run_adapter(self, temp_path: Path, hermes_script: str):
        (temp_path / ".git").mkdir()
        fake_hermes = temp_path / "hermes"
        fake_hermes.write_text(hermes_script, encoding="utf-8")
        fake_hermes.chmod(0o755)

        prompt_file = temp_path / "prompt.md"
        prompt_file.write_text("test prompt", encoding="utf-8")
        context_file = temp_path / "context.json"
        context_file.write_text("{}", encoding="utf-8")
        handoff_file = temp_path / "handoff.json"

        env = os.environ.copy()
        env["PATH"] = f"{temp_path}{os.pathsep}{env['PATH']}"
        env.pop("REPO_AUTOMATION_AGENT_RUNNER", None)
        env.pop("CLAUDE_CODE", None)
        env["BOUNDROOM_AGENT_RUNNER"] = "hermes"
        env["HOMEBREW_NO_AUTO_UPDATE"] = "1"

        result = subprocess.run(
            [
                str(self.script_path),
                "--repo-root",
                str(temp_path),
                "--prompt-file",
                str(prompt_file),
                "--context-file",
                str(context_file),
                "--handoff-file",
                str(handoff_file),
                "--slice-id",
                "test-slice",
            ],
            cwd=str(self.repo_root),
            env=env,
            capture_output=True,
            text=True,
        )
        return result, handoff_file

    def test_adapter_with_fake_hermes_produces_valid_handoff(self):
        """The runner writes the handoff when the agent produces valid JSON."""
        payload = json.dumps(VALID_HANDOFF)
        hermes_script = "#!/usr/bin/env bash\ncat > \"$BOUNDROOM_SUPERVISOR_HANDOFF_FILE\" <<'JSON'\n" + payload + "\nJSON\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            result, handoff_file = self._run_adapter(Path(temp_dir), hermes_script)
            self.assertEqual(result.returncode, 0, msg=f"Adapter failed with stderr: {result.stderr}")
            self.assertTrue(handoff_file.exists(), "Handoff file was not created")
            handoff_data = json.loads(handoff_file.read_text(encoding="utf-8"))
            self.assertEqual(handoff_data, VALID_HANDOFF)
            self.assertEqual(handoff_data["slice_id"], "test-slice")
            tmp_file = handoff_file.with_suffix(handoff_file.suffix + ".tmp")
            self.assertFalse(tmp_file.exists(), f"Temporary file {tmp_file} was not cleaned up")

    def test_adapter_propagates_hermes_failure_without_handoff(self):
        """A failing agent leaves no handoff and a non-zero adapter exit."""
        hermes_script = "#!/usr/bin/env bash\necho 'not json' >&2\nexit 1\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            result, handoff_file = self._run_adapter(Path(temp_dir), hermes_script)
            # The agent's own exit status, not a wrapper refusal (78) before the agent ever ran.
            self.assertEqual(result.returncode, 1, msg=f"stderr: {result.stderr}")
            self.assertIn("not json", result.stderr)
            self.assertFalse(handoff_file.exists(), "Failed run should not create a handoff")


if __name__ == "__main__":
    unittest.main()
