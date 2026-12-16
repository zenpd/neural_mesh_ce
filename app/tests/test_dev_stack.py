"""scripts/dev_stack.sh stops only what this repository started (gap 75 of the end-to-end analysis of 2026-11-26).

The script is sourced, which defines its functions and runs no command, and two throwaway listeners stand in for the
stack: one started from the app folder, one from a folder outside the repository, as another project's UI would be.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]
SCRIPT = APP / "scripts" / "dev_stack.sh"
pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("lsof")), reason="needs bash and lsof")
LISTEN = ("import socket, time; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); "
          "print(s.getsockname()[1], flush=True); time.sleep(120)")


def _listener(cwd: Path) -> tuple[subprocess.Popen, int]:
    proc = subprocess.Popen([sys.executable, "-c", LISTEN], cwd=cwd, stdout=subprocess.PIPE, text=True)
    return proc, int(proc.stdout.readline())


def _stack(*commands: str) -> str:
    """Run functions of the script in one bash, with no settings file read."""
    script = f'source "{SCRIPT}"; ' + "; ".join(commands)
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "NEURALMESH_ENV_FILE": ""})
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_stop_ends_a_listener_of_this_repository_and_leaves_another_folders_running(tmp_path):
    ours, our_port = _listener(APP)
    theirs, their_port = _listener(tmp_path)
    try:
        assert _stack(f"port_state {our_port}", f"port_state {their_port}").split() == ["ours", "other"]
        said = _stack(f"stop_port {their_port}", f"stop_port {our_port}")
        assert f"port {their_port} left running: it belongs to another folder" in said
        ours.wait(timeout=10)
        assert theirs.poll() is None, "the listener of another folder was stopped"
    finally:
        for proc in (ours, theirs):
            if proc.poll() is None:
                proc.kill()


def test_start_leaves_a_port_another_folder_holds_alone(tmp_path):
    theirs, port = _listener(tmp_path)
    try:
        said = _stack(f'launch {port} api "{sys.executable}" -c "raise SystemExit(3)"')
        assert f"api not started: port {port} is held by another folder" in said
        assert theirs.poll() is None
    finally:
        theirs.kill()


def test_a_port_nobody_holds_is_free():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert _stack(f"port_state {port}").split() == ["free"]


def test_restart_node_with_an_unknown_id_stops_nothing():
    done = subprocess.run(["bash", str(SCRIPT), "restart-node", "no-such-node"], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "NEURALMESH_ENV_FILE": "", "PYTHON": sys.executable})
    assert done.returncode == 2 and "no registered node 'no-such-node'" in done.stdout


def _sourced_value(tmp_path: Path, settings: str, shell: str) -> str:
    env_file = tmp_path / "settings.env"
    env_file.write_text(settings)
    done = subprocess.run(["bash", "-c", f'source "{SCRIPT}"; echo "{shell}"'], capture_output=True, text=True, timeout=60,
                          env={**{k: v for k, v in os.environ.items() if k not in {"NEURALMESH_MODEL_POLICY", "NEURALMESH_UI_PORT"}},
                               "NEURALMESH_ENV_FILE": str(env_file), "PYTHON": sys.executable})
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.mark.parametrize("settings, policy", [
    ('NEURALMESH_MODEL_POLICY=""\n', "config/model_policy.dev-standin.json"),  # empty, as the Python code reads it
    ("NEURALMESH_MODEL_POLICY=\n", "config/model_policy.dev-standin.json"),
    ("# NEURALMESH_MODEL_POLICY=config/model_policy.json\n", "config/model_policy.dev-standin.json"),
    ("NEURALMESH_MODEL_POLICY=config/model_policy.json\n", ""),  # set in the file: the script leaves it to the API
])
def test_the_script_reads_the_policy_of_the_settings_file_as_the_python_code_does(tmp_path, settings, policy):
    assert _sourced_value(tmp_path, settings, "${NEURALMESH_MODEL_POLICY:-}") == policy


def test_the_ui_port_comes_from_the_shell_or_the_settings_file(tmp_path):
    assert _sourced_value(tmp_path, "NEURALMESH_UI_PORT=5199\n", "$UI_PORT") == "5199"
    assert _sourced_value(tmp_path, "", "$UI_PORT") == "5173"


def test_sourcing_the_script_writes_nothing():
    """Only start and launch make the log folder, so loading the functions (as these tests do) writes no file."""
    lines = SCRIPT.read_text().splitlines()
    guard = next(i for i, line in enumerate(lines) if line.startswith('[ "${BASH_SOURCE[0]}" != "$0" ]'))
    top_level = [line for line in lines[:guard] if line and not line.startswith((" ", "#", "\t")) and "()" not in line]
    assert not [line for line in top_level if "mkdir" in line or "nohup" in line or ">" in line.split("#")[0]]


SLOW = ("import signal, socket, sys, time; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); "
        "print(s.getsockname()[1], flush=True); "
        "signal.signal(signal.SIGTERM, {handler}); time.sleep(120)")


def _slow_listener(handler: str) -> tuple[subprocess.Popen, int]:
    proc = subprocess.Popen([sys.executable, "-c", SLOW.format(handler=handler)], cwd=APP, stdout=subprocess.PIPE, text=True)
    return proc, int(proc.stdout.readline())


def test_a_restart_waits_for_the_old_process_before_it_starts_again():
    """A process that needs 2 s to exit: wait_free waits for it, so the restart starts the new process."""
    proc, port = _slow_listener("lambda *a: (time.sleep(2), sys.exit(0))")
    try:
        said = _stack(f"stop_port {port}", f"wait_free {port} && echo freed", f"port_state {port}")
        assert said.split()[-2:] == ["freed", "free"]
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_restart_says_so_when_the_old_process_does_not_exit():
    proc, port = _slow_listener("signal.SIG_IGN")
    try:
        done = subprocess.run(["bash", "-c", f'source "{SCRIPT}"; stop_port {port}; wait_free {port} || echo refused'],
                              capture_output=True, text=True, timeout=60,
                              env={**os.environ, "NEURALMESH_ENV_FILE": "", "STACK_WAIT_TRIES": "2"})
        assert "did not exit" in done.stdout and done.stdout.strip().endswith("refused")
    finally:
        proc.kill()
