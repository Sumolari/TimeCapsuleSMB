"""The real helper process when the app goes away mid-operation.

The app quitting closes the helper's stdout. The helper must finish the stage
in progress and the stages after it that the app could not cancel, stop at
the next one it could, and still report its finished event.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]


def start_helper(tmp_path: Path, stages: tuple[str, ...]) -> subprocess.Popen[bytes]:
    markers = tmp_path / "markers"
    markers.mkdir()
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": f"{REPO / 'src'}{os.pathsep}{REPO}",
        "TCAPSULE_STATE_DIR": str(tmp_path / "state"),
        "TCAPSULE_CLIENT": "macos_gui",
    })
    process = subprocess.Popen(
        [sys.executable, "-m", "tests.fixtures.disconnect_helper", str(markers), *stages],
        cwd=REPO, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert process.stdin is not None
    process.stdin.write(json.dumps({"operation": "deploy", "request_id": "r", "params": {}}).encode())
    process.stdin.close()
    return process


def read_until_stage(process: subprocess.Popen[bytes], stage: str) -> list[dict[str, object]]:
    assert process.stdout is not None
    events = []
    for line in process.stdout:
        events.append(json.loads(line))
        if events[-1].get("type") == "stage" and events[-1].get("stage") == stage:
            return events
    raise AssertionError(f"helper exited before {stage}: {process.stderr.read() if process.stderr else ''!r}")


# Each case: the stages, those that still run after the app quits during the
# first, and the stage the helper stops before.
CASES = {
    # The install window runs to its end (the app offers no Cancel in it, its
    # checks included); the helper stops before the reboot wait.
    "migration": (("migrate_xattrs_copy", "replace_software", "check_flash_capacity", "upload_payload",
                   "wait_for_reboot_down"),
                  ("migrate_xattrs_copy", "replace_software", "check_flash_capacity", "upload_payload"),
                  "wait_for_reboot_down"),
    # The boot hook written to Flash is always flushed.
    "flash_write": (("enable_boot", "flush_boot_hook", "wait_for_reboot_down"),
                    ("enable_boot", "flush_boot_hook"), "wait_for_reboot_down"),
}


@pytest.mark.parametrize("case", list(CASES))
def test_closed_pipe_runs_to_the_next_cancellable_stage_then_stops_with_its_events(tmp_path: Path, case: str) -> None:
    stages, ran, stopped_before = CASES[case]
    process = start_helper(tmp_path, stages)
    read_until_stage(process, stages[0])
    # The app quits: nobody reads the helper's output any more.
    assert process.stdout is not None
    process.stdout.close()
    markers = tmp_path / "markers"
    for stage in stages:
        (markers / f"{stage}.release").touch()
    assert process.wait(timeout=60) == 130
    stderr = process.stderr.read().decode() if process.stderr else ""

    events = [json.loads(line) for line in (markers / "events").read_text().splitlines()]
    phases = [event["phase"] for event in events]
    finished = events[-1]

    assert [stage for stage in stages if (markers / f"{stage}.done").exists()] == list(ran)
    assert not (markers / f"{stopped_before}.entered").exists()
    assert "Traceback" not in stderr and "BrokenPipeError" not in stderr
    assert phases == ["started", "finished"]
    assert finished["operation"] == "deploy"
    assert finished["result"] == "cancelled"
    assert finished["error_code"] == "client_disconnected"
    assert finished["details"] == {"stopped_before_stage": stopped_before, "disconnected_during_stage": stages[0]}
