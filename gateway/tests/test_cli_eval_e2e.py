"""`fitt eval e2e` end to end through the CLI, with a stubbed model.

Pins the command's own glue rather than the harness (``test_e2e_eval``,
``tests/e2e/test_e2e_smoke.py``): where the report lands and what the
summary and the sidecar carry.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest
from click.testing import CliRunner

from gateway.cli import main as fitt_cli

from ._llm_stubs import make_response


def _write_config_and_secrets(home: Path) -> None:
    # preflight off: the stubbed model has no server to ping.
    (home / "config.yaml").write_text(
        dedent(
            """
            preflight_reachability: false
            aliases:
              fitt-test: m1
            models:
              - id: m1
                backend: ollama
                endpoint: http://localhost:11434
                model: qwen3:8b
            """
        ).strip(),
        encoding="utf-8",
    )
    secrets = home / "secrets.yaml"
    secrets.write_text(
        dedent(
            """
            allowed_tokens:
              - name: test
                token: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
            """
        ).strip(),
        encoding="utf-8",
    )
    if os.name != "nt":
        secrets.chmod(0o600)


@pytest.fixture
def one_chitchat_run(isolate_fitt_home: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Any]:
    """Run `fitt eval e2e` on the chitchat scenario only, no --out."""
    _write_config_and_secrets(isolate_fitt_home)
    monkeypatch.setenv("FITT_SKIP_SHELL_PROBE", "1")

    async def _reply(**_: Any) -> Any:
        return make_response(content="Hi! Doing well, thanks.", in_tok=1200, out_tok=9)

    monkeypatch.setattr("gateway.router.litellm.acompletion", _reply)

    import gateway.e2e_scenarios as scenarios

    monkeypatch.setattr(scenarios, "seed_scenarios", lambda: [scenarios.chitchat_scenario()])

    result = CliRunner().invoke(fitt_cli, ["eval", "e2e", "--dut", "fitt-test", "--no-exclusive"])
    return isolate_fitt_home, result


def test_the_default_report_lands_in_fitt_home_not_the_run_scratch_home(
    one_chitchat_run: tuple[Path, Any],
) -> None:
    """The command points FITT_HOME at a scratch directory so a run can't
    touch the operator's state. The default report path was computed
    after that switch, so with no --out the report, its sidecar and the
    judge inputs were written into the scratch directory, a temp folder
    (inside the hub's container, one that is gone with it)."""
    home, result = one_chitchat_run

    assert result.exit_code == 0, result.output
    reports = list((home / "eval").glob("e2e-*.md"))
    assert len(reports) == 1, f"no report under {home / 'eval'}; output:\n{result.output}"
    assert reports[0].with_suffix(".json").exists()


def test_the_report_carries_the_runs_model_call_timing(
    one_chitchat_run: tuple[Path, Any],
) -> None:
    home, result = one_chitchat_run

    assert result.exit_code == 0, result.output
    assert "Timing: 1 model calls" in result.output
    (report,) = (home / "eval").glob("e2e-*.md")
    timing = json.loads(report.with_suffix(".json").read_text(encoding="utf-8"))["model_calls"]
    assert timing["calls"] == 1
    assert timing["in_tokens"] == 1200 and timing["out_tokens"] == 9
    assert "Timing: 1 model calls" in report.read_text(encoding="utf-8")
