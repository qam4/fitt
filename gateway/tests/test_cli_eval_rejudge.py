"""`fitt eval rejudge` — re-grade a saved run without the DUT.

The judged harness used to hand each evidence bundle to the judge and
drop it, so a verdict was a one-shot: revisiting one meant re-driving a
non-deterministic model, which confounds a judge-side change with model
variance. That is why the six known cases where an anchored judge
rubber-stamped a wrong harness verdict cannot be revisited — nothing
wrote them down.

These tests pin the CLI glue on the real path: load a persisted sidecar,
shell out to an actual judge subprocess, and report where the anchored
and blind verdicts split. The fake judge decides purely on whether the
prompt contains the objective-verdict section, so a flip proves the mode
reached the subprocess rather than merely reaching the constructor.

The prompt-shaping itself is covered in ``test_e2e_judge.py`` and the
persistence round-trip in ``test_e2e_eval.py``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from click.testing import CliRunner

from gateway.cli import main as fitt_cli
from gateway.e2e_eval import JUDGE_INPUTS_SCHEMA

# Verdict depends only on whether the anchor is present, so anchored and
# blind must disagree on every case. Written to a file rather than passed
# via `-c` because the CLI shlex-splits the command and a Windows path
# full of backslashes would not survive that.
_FAKE_JUDGE = """
import json, sys
prompt = sys.stdin.read()
anchored = "## Objective outcome" in prompt
print(json.dumps({
    "passed": anchored,
    "score": 1.0 if anchored else 0.0,
    "reasoning": "saw the anchor" if anchored else "no anchor supplied",
}))
"""


def _judge_command(tmp_path: Path) -> str:
    """A real subprocess judge, as a shlex-splittable command string."""
    script = tmp_path / "fake_judge.py"
    script.write_text(_FAKE_JUDGE, encoding="utf-8")
    # Forward slashes survive shlex.split on both platforms and Python
    # accepts them on Windows.
    exe = sys.executable.replace("\\", "/")
    return f"{exe} {str(script).replace(chr(92), '/')}"


def _sidecar(tmp_path: Path, *, scenarios: int = 2) -> Path:
    payload = {
        "schema": JUDGE_INPUTS_SCHEMA,
        "dut": "fitt-ec2-gemma4",
        "model": "gemma4:12b",
        "mode": "flat",
        "judge_detail": "standard",
        "ts": "2026-08-25T00:00:00+00:00",
        "inputs": [
            {
                "intent": f"scenario_{i}",
                "rubric": "did it do the thing?",
                "reply": "I did the thing.",
                "tool_sequence": ["cron_add:ok"],
                "outcome_passed": True,
                "outcome_reason": "cron created",
                "snapshot": {"cron_jobs": []},
                "tool_calls": [
                    {"name": "cron_add", "args": {"text": "t"}, "ok": True, "result": "id1"}
                ],
                "loop_status": "ok",
                "error": None,
                "timeline": [],
            }
            for i in range(scenarios)
        ],
    }
    path = tmp_path / "report-judge-inputs.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_rejudge_both_modes_reports_the_flips(tmp_path: Path) -> None:
    """The experiment un-anchoring was built for: same evidence, graded
    twice, and the delta named. A flip is where the anchor was doing the
    deciding rather than the evidence."""
    res = CliRunner().invoke(
        fitt_cli,
        [
            "eval",
            "rejudge",
            "--inputs",
            str(_sidecar(tmp_path)),
            "--judge-command",
            _judge_command(tmp_path),
            "--mode",
            "both",
        ],
    )

    assert res.exit_code == 0, res.output
    assert "2 verdict(s) changed when the anchor was removed" in res.output
    assert "scenario_0" in res.output and "scenario_1" in res.output
    # The blind reasoning is surfaced, since "what did it say instead" is
    # the whole reason to look at a flip.
    assert "no anchor supplied" in res.output


def test_rejudge_single_mode_does_not_claim_a_comparison(tmp_path: Path) -> None:
    """One framing yields verdicts, not a delta. Reporting a flip count
    from a single mode would be a comparison against nothing."""
    res = CliRunner().invoke(
        fitt_cli,
        [
            "eval",
            "rejudge",
            "--inputs",
            str(_sidecar(tmp_path, scenarios=1)),
            "--judge-command",
            _judge_command(tmp_path),
            "--mode",
            "blind",
        ],
    )

    assert res.exit_code == 0, res.output
    assert "changed when the anchor was removed" not in res.output
    assert "Flipped" not in res.output


def test_rejudge_needs_no_gateway_config(tmp_path: Path) -> None:
    """Re-judging reads a file and shells out; it must not require
    config.yaml, secrets, a tunnel or a live model. That's what makes it
    cheap enough to run repeatedly."""
    res = CliRunner(env={"FITT_HOME": str(tmp_path / "nonexistent")}).invoke(
        fitt_cli,
        [
            "eval",
            "rejudge",
            "--inputs",
            str(_sidecar(tmp_path, scenarios=1)),
            "--judge-command",
            _judge_command(tmp_path),
            "--mode",
            "anchored",
        ],
    )

    assert res.exit_code == 0, res.output


def test_rejudge_can_select_one_scenario(tmp_path: Path) -> None:
    res = CliRunner().invoke(
        fitt_cli,
        [
            "eval",
            "rejudge",
            "--inputs",
            str(_sidecar(tmp_path, scenarios=3)),
            "--judge-command",
            _judge_command(tmp_path),
            "--mode",
            "anchored",
            "--scenario",
            "scenario_1",
        ],
    )

    assert res.exit_code == 0, res.output
    assert "re-judging 1 case(s)" in res.output
    assert "scenario_1" in res.output
    assert "scenario_0" not in res.output


def test_rejudge_rejects_a_foreign_schema(tmp_path: Path) -> None:
    """A sidecar from a build whose fields mean something else must be
    refused, not silently graded — a wrong verdict presented confidently
    is the failure mode this whole thread is about."""
    path = tmp_path / "old-judge-inputs.json"
    path.write_text(json.dumps({"schema": 99, "inputs": []}), encoding="utf-8")

    res = CliRunner().invoke(
        fitt_cli,
        [
            "eval",
            "rejudge",
            "--inputs",
            str(path),
            "--judge-command",
            _judge_command(tmp_path),
        ],
    )

    assert res.exit_code == 2
    assert "schema" in res.output


def test_rejudge_refuses_to_let_a_model_grade_itself(tmp_path: Path) -> None:
    """The self-judge guard already protects `eval e2e`; the recorded DUT
    travels in the sidecar so re-judging keeps the same invariant."""
    res = CliRunner().invoke(
        fitt_cli,
        [
            "eval",
            "rejudge",
            "--inputs",
            str(_sidecar(tmp_path, scenarios=1)),
            "--judge-command",
            _judge_command(tmp_path),
            "--judge-alias",
            "fitt-ec2-gemma4",  # same as the recorded DUT
        ],
    )

    assert res.exit_code == 2
