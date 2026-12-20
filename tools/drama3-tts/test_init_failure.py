#!/usr/bin/env python3
"""Init-failure regression test for the Drama 3 TTS server.

Runs the server on an alternate port (8898) with a bogus model id and
``HF_HUB_OFFLINE=1`` so ``load_model`` fails fast from the local cache.
The server must exit non-zero promptly (so launchd ``KeepAlive`` can
restart it) instead of staying alive with ``_ready`` unset.

Run on the .102 host (the venv with mlx-audio lives there), e.g.:

    ~/poc-drama3/mlx-audio-venv/bin/python test_init_failure.py

The venv binary defaults to ``~/poc-drama3/mlx-audio-venv/bin/uvicorn``;
override with the ``DRAMA3_UVICORN`` environment variable.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
UVICORN = os.environ.get(
    "DRAMA3_UVICORN", os.path.expanduser("~/poc-drama3/mlx-audio-venv/bin/uvicorn")
)
PORT = os.environ.get("DRAMA3_TEST_PORT", "8898")
TIMEOUT_SECONDS = 120


def main() -> int:
    env = dict(
        os.environ,
        DRAMA3_MODEL="mlx-community/does-not-exist-drama3-test",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
    )
    started = time.monotonic()
    try:
        result = subprocess.run(
            [UVICORN, "drama3_server:app", "--host", "127.0.0.1", "--port", PORT],
            cwd=HERE,
            env=env,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        print(f"FAIL: server still running after {TIMEOUT_SECONDS}s")
        print((exc.stdout or b"").decode(errors="replace")[-2000:])
        print((exc.stderr or b"").decode(errors="replace")[-2000:])
        return 1

    elapsed = time.monotonic() - started
    print(f"EXITED rc={result.returncode} elapsed={elapsed:.1f}s")
    print("\n".join((result.stdout + result.stderr).splitlines()[-20:]))
    if result.returncode == 0:
        print("FAIL: expected non-zero exit on model load failure")
        return 1
    if "model load failed" not in (result.stdout + result.stderr):
        print("FAIL: expected 'model load failed' in output")
        return 1
    print("PASS: init failure exits the process (launchd KeepAlive can restart), no zombie server")
    return 0


if __name__ == "__main__":
    sys.exit(main())
