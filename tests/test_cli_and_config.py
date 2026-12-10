from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from fido.cli import CommandLoop
from fido.config import ConfigError, FidoConfig, load_config
from fido.core.agent import FidoCore
from fido.core.clock import FixedClock
from fido.core.identity import IdentityError, load_identity

REPO_ROOT = Path(__file__).resolve().parents[1]


def run(core: FidoCore, *lines: str) -> str:
    output: list[str] = []
    loop = CommandLoop(core, out=output.append)
    for line in lines:
        loop.handle(line)
    return "\n".join(output)


def test_full_owner_workflow_across_restart(config: FidoConfig, clock: FixedClock) -> None:
    core = FidoCore.create(config, clock=clock)
    out = run(core, "/remember preferred_language = pt-BR", "hello")
    assert "Saved memory m-" in out
    assert "[mock]" in out
    core.close()

    core = FidoCore.create(config, clock=clock)
    out = run(core, "/memories")
    assert "preferred_language = pt-BR" in out
    memory_id = core.list_memories()[0].id

    out = run(core, "/remember preferred_language = en-US")
    assert "Updated memory" in out and "(was: pt-BR)" in out

    out = run(core, f"/forget {memory_id}", "/memories")
    assert "Forgot" in out and "No memories saved" in out
    core.close()


def test_simulation_commands_and_state(core: FidoCore) -> None:
    out = run(core, "/state")
    assert "battery unknown (no telemetry)" in out
    assert "mock (simulated responses)" in out

    out = run(core, "/simulate battery 10")
    assert "low_battery / tired" in out
    out = run(core, "/simulate charging on", "/state")
    assert "charging / happy" in out
    assert "battery 10% [SIMULATED]" in out

    out = run(core, "/events 3")
    assert "device.charging_started" in out and "[simulation]" in out


def test_bad_commands_fail_clearly(core: FidoCore) -> None:
    out = run(
        core,
        "/remember nonsense",
        "/remember api_key = abc",
        "/simulate battery 150",
        "/simulate charging maybe",
        "/forget m-doesnotexist",
        "/whatever",
    )
    assert "Usage: /remember" in out
    assert "Refused:" in out
    assert "Usage: /simulate battery" in out
    assert "No memory with id" in out
    assert "Unknown command /whatever" in out
    assert core.list_memories() == []


def test_exit_command_stops_loop(core: FidoCore) -> None:
    assert CommandLoop(core, out=lambda _: None).handle("/exit") is False


def test_slash_commands_are_never_sent_to_the_model(core: FidoCore) -> None:
    run(core, "/state", "/memories", "/help")
    assert core.repo.count_messages() == 0


def test_config_defaults_are_offline_mock() -> None:
    cfg = load_config(env={})
    assert cfg.provider == "mock"
    assert cfg.network_enabled is False
    assert cfg.timezone == "America/New_York"


@pytest.mark.parametrize(
    "env",
    [
        {"FIDO_PROVIDER": "openai"},
        {"FIDO_NETWORK_ENABLED": "true"},
        {"FIDO_TIMEZONE": "Mars/Olympus"},
        {"FIDO_HISTORY_LIMIT": "-1"},
    ],
)
def test_unsupported_settings_are_rejected(env: dict[str, str]) -> None:
    with pytest.raises(ConfigError):
        load_config(env=env)


def test_shipped_identity_is_valid() -> None:
    identity = load_identity(REPO_ROOT / "config" / "identity.json")
    assert identity.name == "FIDO"
    assert identity.baseline.mood == 65
    assert set(identity.languages.supported) == {"pt-BR", "en-US"}


def test_broken_identity_fails_clearly(tmp_path: Path) -> None:
    bad = tmp_path / "identity.json"
    bad.write_text('{"name": "FIDO"}')
    with pytest.raises(IdentityError, match="invalid"):
        load_identity(bad)
    with pytest.raises(IdentityError, match="not found"):
        load_identity(tmp_path / "missing.json")


def test_python_dash_m_fido_runs_offline(tmp_path: Path) -> None:
    """End-to-end: the real entry point, a fresh database, piped input, no network."""
    env = {
        "FIDO_DB_PATH": str(tmp_path / "e2e.db"),
        "FIDO_LOG_PATH": "off",
        "PATH": "/usr/bin:/bin",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "fido"],
        input="hi\n/remember project = FIDO\n/exit\n",
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        cwd=REPO_ROOT,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "[mock]" in proc.stdout
    assert "Saved memory" in proc.stdout
    assert (tmp_path / "e2e.db").exists()
