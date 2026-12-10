"""The LaunchAgent definition (D41): valid plist, restarts on exit, no secrets inside."""

from __future__ import annotations

import importlib.util
import plistlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "gateway_agent", ROOT / "scripts" / "gateway_agent.py"
)
assert spec and spec.loader
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


def test_plist_keeps_gateway_alive_without_secrets(tmp_path: Path) -> None:
    raw = agent.render(repo=Path("/repo"), log=tmp_path / "g.log")
    data = plistlib.loads(raw)
    assert data["Label"] == "com.fido.gateway"
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True
    assert data["ThrottleInterval"] >= 10
    assert data["ProgramArguments"] == ["/repo/scripts/run-gateway.sh"]
    text = raw.decode()
    for secret_name in ("GEMINI_API_KEY", "FIDO_DEVICE_TOKEN", "Bearer"):
        assert secret_name not in text


def test_launcher_reads_keychain_and_is_executable() -> None:
    script = ROOT / "scripts" / "run-gateway.sh"
    assert script.stat().st_mode & 0o111
    body = script.read_text()
    assert "security find-generic-password" in body and "exec" in body
    assert "echo $GEMINI_API_KEY" not in body and "set -x" not in body
