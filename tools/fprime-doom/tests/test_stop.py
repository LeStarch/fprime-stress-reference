""" Tests of fprime-doom's stop handling, with stand-in child processes

Each test runs run_and_stop in a driver process of its own (so the stop
signals never reach pytest) around a stand-in "fprime-yamcs" that starts
a helper of its own, as the real one starts java and the flight software.
"""
import fcntl
import os
import pty
import signal
import subprocess
import sys
import termios
import textwrap
import time
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src"

# Driver: fprime-doom's run_and_stop around the stand-in, with short waits.
DRIVER = textwrap.dedent("""
    import signal, sys
    from fprime_doom.__main__ import run_and_stop
    sequence = ((signal.SIGINT, 1.0), (signal.SIGTERM, 1.0), (signal.SIGKILL, 2.0))
    sys.exit(run_and_stop([sys.executable, sys.argv[1], sys.argv[2], sys.argv[3]], cwd=".", sequence=sequence))
""")

# Stand-in: starts one helper in its group, records both pids, then
# behaves as the mode says. The helper runs the same script as "helper".
STAND_IN = textwrap.dedent("""
    import os, signal, subprocess, sys, time
    mode, pid_file = sys.argv[1], sys.argv[2]
    role = sys.argv[3] if len(sys.argv) > 3 else "parent"
    if mode == "stubborn" or (mode == "stubborn-helper" and role == "helper"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    elif mode != "plain":
        signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    if role == "parent":
        helper = subprocess.Popen([sys.executable, __file__, mode, pid_file, "helper"])
        with open(pid_file, "w") as handle:
            handle.write(f"{os.getpid()} {helper.pid}")
        if mode == "exits-first":
            time.sleep(0.5)
            os._exit(7)
    time.sleep(120)
""")


def alive(pid: int) -> bool:
    """ Whether pid is a running (not zombie) process """
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return fields[0] != "Z"


class Run:
    """ One driver process with its stand-in and helper """

    def __init__(self, tmp_path: Path, mode: str, terminal: bool = False, ignore=()):
        driver = tmp_path / "driver.py"
        stand_in = tmp_path / "stand_in.py"
        self.pid_file = tmp_path / "pids"
        driver.write_text(DRIVER)
        stand_in.write_text(STAND_IN)
        environment = dict(os.environ, PYTHONPATH=str(SOURCE))
        self.master = None
        streams = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if terminal:
            # The driver leads a session whose controlling terminal is a
            # pseudo-terminal, as under a terminal emulator.
            self.master, slave = pty.openpty()
            streams = dict(stdin=slave, stdout=slave, stderr=slave)

        def prepare():
            for signum in ignore:
                signal.signal(signum, signal.SIG_IGN)
            if terminal:
                fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        self.driver = subprocess.Popen(
            [sys.executable, str(driver), str(stand_in), mode, str(self.pid_file)],
            env=environment, start_new_session=True, preexec_fn=prepare, **streams)
        if terminal:
            os.close(slave)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (self.pid_file.exists() and self.pid_file.read_text().count(" ")):
            time.sleep(0.02)
        self.parent, self.helper = (int(pid) for pid in self.pid_file.read_text().split())
        time.sleep(0.3)  # let the helper install its handlers

    def close_terminal(self):
        """ Close the terminal: SIGHUP to the driver, and its output fails """
        os.close(self.master)
        self.master = None

    def finish(self, timeout: float):
        """ Wait for the driver; returns (exit code, output, seconds) """
        start = time.monotonic()
        output, _ = self.driver.communicate(timeout=timeout)
        return self.driver.returncode, output, time.monotonic() - start

    def kill(self):
        if self.master is not None:
            os.close(self.master)
        for pid in (self.driver.pid, self.parent, self.helper):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.fixture
def start(tmp_path):
    runs = []

    def make(mode, **options):
        runs.append(Run(tmp_path, mode, **options))
        return runs[-1]
    yield make
    for run in runs:
        run.kill()


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT])
def test_stop_signal_stops_the_group(start, signum):
    run = start("polite")
    os.kill(run.driver.pid, signum)
    code, output, seconds = run.finish(10)
    assert code == 128 + signum
    assert "Traceback" not in output
    assert f"{signal.Signals(signum).name} received" in output
    assert not alive(run.parent) and not alive(run.helper)
    assert seconds < 1.0  # an orderly stop does not wait out the sequence


@pytest.mark.parametrize("mode", ["stubborn", "stubborn-helper"])
def test_processes_that_ignore_the_stop_are_killed(start, mode):
    run = start(mode)
    os.kill(run.driver.pid, signal.SIGTERM)
    code, output, seconds = run.finish(10)
    assert code == 128 + signal.SIGTERM
    assert not alive(run.parent) and not alive(run.helper)
    assert 2.0 <= seconds < 4.0  # the SIGINT and SIGTERM waits, then SIGKILL
    assert "still running" not in output


def test_second_signal_during_the_stop_kills_at_once(start):
    run = start("stubborn")
    os.kill(run.driver.pid, signal.SIGTERM)
    time.sleep(0.3)
    os.kill(run.driver.pid, signal.SIGINT)
    code, output, seconds = run.finish(10)
    assert code == 128 + signal.SIGTERM  # the first signal names the exit
    assert "SIGINT during the stop" in output
    assert "Traceback" not in output
    assert not alive(run.parent) and not alive(run.helper)
    assert seconds < 1.5


def test_child_that_exits_first_takes_its_helpers_with_it(start):
    run = start("exits-first")
    code, output, _ = run.finish(10)
    assert code == 7
    assert "exited with 7" in output
    assert not alive(run.parent) and not alive(run.helper)


def test_processes_outside_the_group_are_left_alone(start):
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        run = start("stubborn")
        os.kill(run.driver.pid, signal.SIGTERM)
        run.finish(10)
        assert not alive(run.helper)
        assert alive(bystander.pid)
        assert os.getpgid(bystander.pid) != run.parent
    finally:
        bystander.kill()
        bystander.wait()


@pytest.mark.parametrize("mode", ["polite", "stubborn"])
def test_closing_the_terminal_stops_the_group(start, mode):
    run = start(mode, terminal=True)
    run.close_terminal()
    code, _, seconds = run.finish(10)
    assert code == 128 + signal.SIGHUP
    assert not alive(run.parent) and not alive(run.helper)
    assert seconds < (1.0 if mode == "polite" else 4.0)


def test_failing_output_does_not_skip_the_stop(start, tmp_path):
    """ say() on a dead stream neither raises nor leaves the stream broken """
    script = tmp_path / "say.py"
    script.write_text(textwrap.dedent("""
        import os, sys
        from fprime_doom.__main__ import say
        os.close(1)
        say("lost")
        say("lost again")
        print("later output", flush=True)
        sys.exit(3)
    """))
    result = subprocess.run([sys.executable, str(script)], env=dict(os.environ, PYTHONPATH=str(SOURCE)),
                            stderr=subprocess.PIPE, text=True)
    assert result.returncode == 3
    assert result.stderr == ""


def test_signal_ignored_on_entry_stays_ignored(start):
    """ As under nohup: SIGHUP is ignored, SIGTERM still stops everything """
    run = start("polite", ignore=(signal.SIGHUP,))
    os.kill(run.driver.pid, signal.SIGHUP)
    time.sleep(1.0)
    assert run.driver.poll() is None
    assert alive(run.parent) and alive(run.helper)
    os.kill(run.driver.pid, signal.SIGTERM)
    code, output, _ = run.finish(10)
    assert code == 128 + signal.SIGTERM
    assert "SIGHUP" not in output
    assert not alive(run.parent) and not alive(run.helper)


def test_orderly_stop_works_when_sigint_was_ignored_on_entry(start):
    """ As a background job of a script: the stop still begins with SIGINT """
    run = start("plain", ignore=(signal.SIGINT,))
    os.kill(run.driver.pid, signal.SIGINT)
    time.sleep(0.5)
    assert run.driver.poll() is None and alive(run.parent)
    os.kill(run.driver.pid, signal.SIGTERM)
    code, _, seconds = run.finish(10)
    assert code == 128 + signal.SIGTERM
    assert not alive(run.parent) and not alive(run.helper)
    assert seconds < 1.0
