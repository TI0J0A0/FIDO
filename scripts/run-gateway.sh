#!/bin/zsh
# Start the FIDO gateway with secrets from the macOS Keychain (D41).
# Used by the LaunchAgent (scripts/gateway_agent.py) and runnable by hand. Prints no secrets.
set -u
cd "$(dirname "$0")/.." || exit 1

GEMINI_API_KEY="$(security find-generic-password -a "$USER" -s fido-gemini -w 2>/dev/null)"
FIDO_DEVICE_TOKEN="$(security find-generic-password -a "$USER" -s fido-device-token -w 2>/dev/null)"
if [[ -z "$GEMINI_API_KEY" || -z "$FIDO_DEVICE_TOKEN" ]]; then
  echo "run-gateway: a Keychain secret is missing (fido-gemini or fido-device-token)" >&2
  sleep 30  # keeps launchd from restarting in a tight loop while the Keychain is locked
  exit 1
fi
export GEMINI_API_KEY FIDO_DEVICE_TOKEN
export FIDO_PROVIDER="${FIDO_PROVIDER:-gemini}"
export FIDO_GEMINI_TIER="${FIDO_GEMINI_TIER:-paid}"
export FIDO_VOICE_TTS="${FIDO_VOICE_TTS:-gemini}"
export PYTHONUNBUFFERED=1
UV="$(command -v uv || echo /opt/homebrew/bin/uv)"
exec "$UV" run fido --gateway
