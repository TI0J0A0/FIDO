"""Install, remove, or inspect the macOS LaunchAgent that keeps the FIDO gateway running (D41).

    python3 scripts/gateway_agent.py install     # start now, at every login, and after a crash
    python3 scripts/gateway_agent.py uninstall   # stop it and remove the agent (rollback)
    python3 scripts/gateway_agent.py status

The agent runs scripts/run-gateway.sh, which reads the secrets from the Keychain at start. The
generated plist holds paths only, never secrets. Logs: ~/Library/Logs/fido-gateway.log
(the gateway never logs tokens, audio, transcripts or memories).

Design notes for study: launchd is macOS's service manager. RunAtLoad starts the job at login,
KeepAlive restarts it whenever it exits, and ThrottleInterval spaces restarts so a crash loop
cannot hog the Mac. Stdlib only, so it runs with the system python3.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.fido.gateway"
REPO = Path(__file__).resolve().parent.parent
AGENT = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
LOG = Path.home() / "Library" / "Logs" / "fido-gateway.log"
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def render(repo: Path = REPO, log: Path = LOG) -> bytes:
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [str(repo / "scripts" / "run-gateway.sh")],
            "WorkingDirectory": str(repo),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 10,
            "ProcessType": "Interactive",  # voice latency matters: not a background-QoS job
            "EnvironmentVariables": {"PATH": PATH},
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log),
        }
    )


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=False)


def install() -> int:
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{LABEL}")  # replace an older copy, if any
    AGENT.write_bytes(render())
    result = _launchctl("bootstrap", domain, str(AGENT))
    if result.returncode != 0:
        print(f"launchctl bootstrap failed: {result.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"Installed {AGENT}\nLogs: {LOG}")
    return 0


def uninstall() -> int:
    _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    if AGENT.exists():
        AGENT.unlink()
    print("Removed the FIDO gateway agent. Start it by hand with scripts/run-gateway.sh.")
    return 0


def status() -> int:
    result = _launchctl("print", f"gui/{os.getuid()}/{LABEL}")
    if result.returncode != 0:
        print("not installed")
        return 1
    for line in result.stdout.splitlines():
        if line.strip().startswith(("state =", "pid =", "runs =", "last exit code =")):
            print(line.strip())
    return 0


def main(argv: list[str]) -> int:
    commands = {"install": install, "uninstall": uninstall, "status": status}
    if len(argv) != 2 or argv[1] not in commands:
        print(__doc__)
        return 2
    return commands[argv[1]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
