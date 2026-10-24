"""Shared pytest fixtures for the gateway test suite."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def fixtures_dir() -> Path:
    """Return the path to the tests/fixtures directory."""
    return Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def isolate_fitt_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect ~/.fitt to a pytest-managed tmp dir.

    This prevents tests from ever reading or writing to the real
    ~/.fitt directory on the developer's machine. Tests that need a
    specific fitt-home layout can still create files under the returned
    path.
    """
    fake_home = tmp_path / "fitt-home"
    fake_home.mkdir()
    monkeypatch.setenv("FITT_HOME", str(fake_home))
    # HOME/USERPROFILE override for code that uses Path.home() directly
    monkeypatch.setenv("HOME", str(tmp_path))
    if os.name == "nt":
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
    # Skip the Phase 4.7 shell probe by default. Tests that
    # exercise project_shell or the probe itself unset or
    # override this. Avoids a ~2s subprocess tax on every
    # ``create_app`` call.
    monkeypatch.setenv("FITT_SKIP_SHELL_PROBE", "1")
    return fake_home


@pytest.fixture(autouse=True)
def stub_backend_reachability(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the router's pre-flight reachability gate off the network.

    ``router.dispatch`` pings each candidate backend before dispatching
    to it, which is a real HTTP request. Left unstubbed, a test's verdict
    depends on what happens to be listening on the machine running the
    suite -- which is not a property a test may have.

    The lived failure (CI run 40126678768): ``test_cli_eval_record``
    writes a config binding ``http://localhost:11434`` and stubs
    ``litellm.acompletion``. On a dev box with Ollama running the ping
    succeeded, the dispatch was recorded, and the test passed. In CI
    nothing answers that port, so the gate skipped the only candidate,
    no dispatch was recorded, and it failed ``assert 0 >= 1``. The test
    itself was blameless; it just never meant to exercise the network.

    Default here is "every backend reachable", so dispatch proceeds
    exactly as it did before the gate existed. Tests that are *about*
    the gate opt out with ``@pytest.mark.real_reachability`` and stub
    the transport layer with respx instead -- see the pre-flight section
    of ``test_router.py``.

    Same spirit as ``FITT_SKIP_SHELL_PROBE`` above: a test suite should
    not reach for real services to decide whether it passes.
    """
    if "real_reachability" in request.keywords:
        return

    from gateway.reachability import ReachabilityResult

    async def _always_reachable(model: Any, **_kwargs: Any) -> ReachabilityResult:
        return ReachabilityResult(model.id, True, 0)

    monkeypatch.setattr("gateway.router.check_reachable_standalone", _always_reachable)
