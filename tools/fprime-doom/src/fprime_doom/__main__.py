""" fprime-doom: one-shot DOOM-over-YAMCS launcher.

Wraps fprime-yamcs with everything the fprime-stress-reference
deployment needs:

- loads the doom-display yamcs-web extension from lib/fprime-stress,
- keeps the high-rate frame/palette telemetry realtime-only (never
  archived, never parameter-cached),
- launches the flight software binary alongside YAMCS,
- fetches the shareware DOOM WAD first if it is missing,
- selects the game: DOOM (default) or Chex Quest (--game chex),
- stops everything it started (fprime-yamcs, YAMCS, the flight software
  and the helper processes) when it receives SIGINT, SIGTERM or SIGHUP,
  or when fprime-yamcs exits.

Run from anywhere inside the fprime-stress-reference checkout:

    fprime-doom
    fprime-doom --game chex

Chex Quest is never fetched implicitly: chex.wad is General Mills' property, so a
user who has the right to use it fetches it explicitly with
`fprime-get-doom --game chex`.
"""
import argparse
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Channels that must flow in and out of YAMCS without being archived.
REALTIME_ONLY_CHANNELS = [
    "DoomSubtopology.frameTlmProcessor.FrameRow*",
    "DoomSubtopology.frameTlmProcessor.PaletteOut",
]
WEB_EXTENSION_RELATIVE = Path("lib/fprime-stress/yamcs-plugin/doom-display")
DEPLOYMENT_NAME = "FprimeStressReference_ReferenceDeployment"
# Read by the flight software binary when it is launched without -g;
# fprime-yamcs cannot forward option arguments to the binary.
GAME_ENVIRONMENT_VARIABLE = "FPRIME_STRESS_GAME"
DEFAULT_GAME = "doom"
# Files each game needs in the deployment's data/ directory. The engine
# identifies Chex Quest by the WAD name; no chex.deh is needed.
GAME_FILES = {
    "doom": ["doom1.wad"],
    "chex": ["chex.wad"],
}

# Signals that stop the launcher and everything it started.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
# Stop sequence sent to the launched process group: each signal, then the
# seconds to wait for the group to empty before the next one. SIGINT is
# first because it is the orderly shutdown fprime-yamcs implements.
STOP_SEQUENCE = (
    (signal.SIGINT, 10.0),
    (signal.SIGTERM, 5.0),
    (signal.SIGKILL, 5.0),
)
POLL_SECONDS = 0.1


def say(message: str, stream=None) -> None:
    """ Print a message; a closed terminal must never stop the launcher

    When the stream is gone (its terminal was closed) it is pointed at
    the null device, so nothing printed later can fail either.
    """
    stream = sys.stdout if stream is None else stream
    try:
        print(message, file=stream, flush=True)
    except (OSError, ValueError):
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            if null != stream.fileno():
                os.dup2(null, stream.fileno())
                os.close(null)
        except (OSError, ValueError):
            pass


def group_exists(group: int) -> bool:
    """ Whether any process is left in the process group """
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def signal_group(group: int, signum: int) -> None:
    """ Send signum to the process group; a group that is already gone is fine """
    try:
        os.killpg(group, signum)
    except ProcessLookupError:
        pass


def heed_stop_sequence() -> None:
    """ In the launched command: act on the signals of the stop sequence

    A launcher started with SIGINT ignored (a background job of a script)
    would pass that on, and the orderly stop would be ignored too.
    """
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, signal.SIG_DFL)


def stop_group(child: subprocess.Popen, received: list, sequence=STOP_SEQUENCE) -> bool:
    """ Stop the process group led by child; True when nothing is left of it

    Walks the stop sequence, waiting after each signal for the group to
    empty. A stop signal that arrives during the stop (received grows)
    skips straight to the last step, SIGKILL.
    """
    group = child.pid
    seen = len(received)
    step = 0
    while step < len(sequence):
        signum, wait_seconds = sequence[step]
        if not group_exists(group):
            break
        signal_group(group, signum)
        deadline = time.monotonic() + wait_seconds
        impatient = False
        while time.monotonic() < deadline:
            child.poll()  # reap, so that the group can empty
            if not group_exists(group):
                break
            if len(received) > seen and step < len(sequence) - 1:
                seen = len(received)
                impatient = True
                break
            time.sleep(POLL_SECONDS)
        if impatient:
            say(f"[INFO] fprime-doom: {signal.Signals(received[-1]).name} during the stop; killing what remains")
            step = len(sequence) - 1
        else:
            step += 1
    child.poll()
    return not group_exists(group)


def run_and_stop(command, cwd, env=None, sequence=STOP_SEQUENCE) -> int:
    """ Run command in its own process group and leave nothing of it behind

    The command and all it starts form one process group, so only
    processes this launcher started are ever signalled. Returns the
    command's exit code, or 128 + signal number when a stop signal ended
    the run or a signal killed the command.
    """
    received = []
    previous = {}
    for signum in STOP_SIGNALS:
        # A signal ignored on entry (nohup, a background job) stays ignored.
        if signal.getsignal(signum) is not signal.SIG_IGN:
            previous[signum] = signal.signal(signum, lambda number, _frame: received.append(number))
    child = None
    try:
        child = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True, preexec_fn=heed_stop_sequence)
        while not received and child.poll() is None:
            time.sleep(POLL_SECONDS)
        if received:
            say(f"[INFO] fprime-doom: {signal.Signals(received[0]).name} received; stopping {command[0]}")
        elif group_exists(child.pid):
            say(f"[INFO] fprime-doom: {command[0]} exited with {child.returncode}; stopping what it left running")
    finally:
        # Whatever happened above, nothing this launcher started is left.
        try:
            if child is not None and not stop_group(child, received, sequence):
                say(f"[ERROR] fprime-doom: processes of group {child.pid} are still running", sys.stderr)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
    if received:
        return 128 + received[0]
    # A command killed by a signal is reported the way a shell does.
    return child.returncode if child.returncode >= 0 else 128 - child.returncode


def find_project_root(start: Path) -> Path:
    """ Walk up from start to the directory containing settings.ini """
    for candidate in [start] + list(start.parents):
        if (candidate / "settings.ini").is_file() and (candidate / "lib" / "fprime-stress").is_dir():
            return candidate
    raise SystemExit(
        "[ERROR] Not inside an fprime-stress-reference checkout (no settings.ini found). "
        "Run from the project root or pass --project-root."
    )


def find_deployment_dir(project_root: Path) -> Path:
    """ Locate the build-artifacts deployment directory for the host platform """
    artifacts = project_root / "build-artifacts"
    matches = sorted(artifacts.glob(f"*/{DEPLOYMENT_NAME}"))
    if not matches:
        raise SystemExit(
            f"[ERROR] No {DEPLOYMENT_NAME} under {artifacts}. "
            "Build first: fprime-util generate && fprime-util build"
        )
    if len(matches) > 1:
        native = [m for m in matches if m.parent.name in (os.uname().sysname,)]
        matches = native or matches
    return matches[0]


def ensure_game_files(game: str, project_root: Path, deployment_dir: Path) -> None:
    """ Check the selected game's files; only the shareware DOOM WAD is fetched """
    data = deployment_dir / "data"
    missing = [name for name in GAME_FILES[game] if not (data / name).is_file()]
    if not missing:
        return
    if game != "doom":
        raise SystemExit(
            f"[ERROR] Chex Quest was requested but {', '.join(missing)} missing from {data}. "
            "Chex Quest is General Mills' property and is not fetched automatically: "
            "if you have the right to use it, run `fprime-get-doom --game chex` (see the README) and retry. "
            "DOOM was not started in its place."
        )
    wad = data / missing[0]
    say(f"[INFO] {wad} missing; fetching shareware WAD with fprime-get-doom")
    code = run_and_stop(["fprime-get-doom"], cwd=project_root)
    if code > 128:
        raise SystemExit(code)  # stopped by a signal
    if code != 0 or not wad.is_file():
        raise SystemExit("[ERROR] fprime-get-doom failed; provide a WAD manually and retry.")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="fprime-doom",
        description="Launch YAMCS + the DOOM web display + the fprime-stress-reference "
                    "flight software. Extra arguments are forwarded to fprime-yamcs.",
    )
    parser.add_argument("--project-root", type=Path, default=None,
                        help="fprime-stress-reference checkout root [default: auto-detected]")
    parser.add_argument("--no-app", action="store_true",
                        help="Do not launch the flight software binary (attach your own)")
    parser.add_argument("--game", choices=sorted(GAME_FILES), default=None,
                        help="Game the flight software runs: doom or chex (Chex Quest; run "
                             f"`fprime-get-doom --game chex` first) [default: ${GAME_ENVIRONMENT_VARIABLE}, else {DEFAULT_GAME}]. "
                             "Ignored with --no-app")
    args, passthrough = parser.parse_known_args(argv)
    if args.game is None:
        args.game = os.environ.get(GAME_ENVIRONMENT_VARIABLE) or DEFAULT_GAME
        if args.game not in GAME_FILES:
            parser.error(f"{GAME_ENVIRONMENT_VARIABLE}={args.game!r}: expected one of {', '.join(sorted(GAME_FILES))}")
    return args, passthrough


def launch(argv=None):
    """ Check the checkout, then run fprime-yamcs with the flight software until stopped """
    args, passthrough = parse_args(sys.argv[1:] if argv is None else argv)
    project_root = (args.project_root or find_project_root(Path.cwd())).resolve()
    deployment_dir = find_deployment_dir(project_root)
    dictionary = deployment_dir / "dict" / "ReferenceDeploymentTopologyDictionary.json"
    app = deployment_dir / "bin" / DEPLOYMENT_NAME
    extension_dir = project_root / WEB_EXTENSION_RELATIVE
    for path, what in [(dictionary, "dictionary"), (extension_dir, "doom-display extension")]:
        if not path.exists():
            raise SystemExit(f"[ERROR] Missing {what}: {path}")

    command = ["fprime-yamcs", "--dictionary", str(dictionary),
               "--yamcs-web-extension-dirs", str(extension_dir),
               "--yamcs-realtime-only-channels", *REALTIME_ONLY_CHANNELS]
    if args.no_app:
        command.append("-n")
    else:
        if not app.is_file():
            raise SystemExit(f"[ERROR] Missing flight software binary: {app}")
        ensure_game_files(args.game, project_root, deployment_dir)
        command += ["--app", str(app)]
    command += passthrough

    # The project fprime-gds.yml carries GDS-only options (gui-port, ...)
    # that fprime-yamcs does not understand; mask the auto-loaded config.
    empty_config = None
    if not any(arg in ("-c", "--config") or arg.startswith("--config=") for arg in passthrough):
        with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as handle:
            handle.write("command-line-options: {}\n")
            empty_config = Path(handle.name)
        command += ["-c", str(empty_config)]

    # The binary launched by fprime-yamcs inherits this environment.
    environment = dict(os.environ)
    environment[GAME_ENVIRONMENT_VARIABLE] = args.game
    say(f"[INFO] fprime-doom: game={args.game}: {' '.join(command)}")
    say("[INFO] YAMCS web UI: http://localhost:8090 - click the DOOM button, then Start.")
    try:
        # Run from the project root so the binary's relative WAD search works.
        return run_and_stop(command, cwd=project_root, env=environment)
    finally:
        if empty_config is not None:
            empty_config.unlink(missing_ok=True)


def main(argv=None):
    """ Console entry point: Ctrl-C outside a launched run exits without a traceback """
    try:
        return launch(argv)
    except KeyboardInterrupt:
        return 128 + signal.SIGINT


if __name__ == "__main__":
    sys.exit(main())
