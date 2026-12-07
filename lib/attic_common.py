"""Helpers shared by the attic dispatcher, setup and tweak scripts; standard library only."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile

NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
VERSION = re.compile(r"(?:TrueNAS-(?:SCALE-)?)?(\d+(?:\.\d+)+)")
SYSTEMCTL = "/usr/bin/systemctl"
SYSTEMD_ANALYZE = "/usr/bin/systemd-analyze"
MIDCLT = "/usr/bin/midclt"
PYTHON = "/usr/bin/python3"
UNITS = Path("/run/systemd/system")
PERSISTENT = Path("/etc/systemd/system")
SAFE_PATH = re.compile(r"[A-Za-z0-9._/-]+")
CALENDAR = re.compile(r"[A-Za-z0-9*:/,.~ -]{1,100}")
# Middleware jobs that change apps or Docker; cleanup waits for them to finish.
BUSY_JOBS = ("app.", "docker.", "update.")
BUSY_APP_STATES = {"DEPLOYING", "STOPPING"}


def secure_path(path: Path) -> None:
    """Check root ownership, POSIX write permissions and symlinks before trusting a path."""
    for item in (path, *path.parents):
        if item.is_symlink():
            raise ValueError(f"Symlink is not allowed: {item}")
        info = item.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError(f"Must be root-owned and not group/world-writable: {item}")


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Replace a file atomically within its existing parent directory."""
    fd, name = tempfile.mkstemp(prefix=".attic-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def truenas_version() -> str:
    """Return the bare release from /etc/version, with or without a product prefix."""
    content = Path("/etc/version").read_text().strip()
    match = VERSION.fullmatch(content)
    if not match:
        raise ValueError(f"This installer requires TrueNAS; /etc/version contains: {content}")
    return match.group(1)


def read_protected(path: Path) -> str | None:
    """Read local state; only a missing file is absent, a denied read stays an error."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Symlink is not allowed: {path}")
    if os.geteuid() == 0:
        secure_path(path)
    return path.read_text()


def read_enabled(root: Path) -> list[str]:
    content = read_protected(root / "local/enabled.json")
    if content is None:
        return []
    names = json.loads(content)
    if (not isinstance(names, list)
            or any(not isinstance(name, str) or not NAME.fullmatch(name) for name in names)
            or len(names) != len(set(names))):
        raise ValueError("local/enabled.json must be a list of unique tweak names")
    return sorted(names)


def parse_object(content: str, path: Path) -> dict:
    config = json.loads(content)
    if not isinstance(config, dict):
        raise ValueError(f"Configuration must be a JSON object: {path}")
    return config


def config_paths(root: Path, name: str) -> tuple[Path, Path]:
    """Defaults are versioned beside the tweak; overrides survive repository updates."""
    return root / "tweaks" / name / "config.json", root / "local/config" / f"{name}.json"


def read_config(root: Path, name: str, validate) -> dict:
    """Merge local overrides over versioned defaults and validate the result."""
    defaults, override = config_paths(root, name)
    config = parse_object(read_protected(defaults) or "{}", defaults)
    content = read_protected(override)
    if content is not None:
        config.update(parse_object(content, override))
    validate(config)
    return config


def edit_config(root: Path, name: str, validate, apply=None) -> None:
    """Edit the effective configuration and store only values that differ from defaults.

    Invalid edits never replace saved overrides. A key removed in the editor
    returns to its default. If apply fails, the previous overrides are restored.
    """
    current = read_config(root, name, validate)
    defaults_path, override = config_paths(root, name)
    defaults = parse_object(read_protected(defaults_path) or "{}", defaults_path)
    override.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.geteuid() == 0:
        secure_path(override.parent)
    fd, temporary = tempfile.mkstemp(prefix=".edit-", suffix=".json", dir=override.parent)
    candidate = Path(temporary)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(current, stream, indent=2)
            stream.write("\n")
        editor = shlex.split(os.environ.get("EDITOR", "vi"))
        if not editor:
            raise ValueError("EDITOR must name an editor")
        subprocess.run([*editor, str(candidate)], check=True)
        content = read_protected(candidate)
        if content is None:
            raise ValueError("The editor removed the temporary file; nothing was saved")
        edited = {**defaults, **parse_object(content, candidate)}
        validate(edited)
        if edited == current:
            return
        previous = override.read_bytes() if override.exists() else None
        write_overrides(override, {key: value for key, value in edited.items()
                                   if key not in defaults or defaults[key] != value})
        try:
            if apply:
                apply()
        except Exception:
            if previous is None:
                override.unlink(missing_ok=True)
            else:
                atomic_write(override, previous, 0o600)
            raise
    finally:
        candidate.unlink(missing_ok=True)


def write_overrides(path: Path, changes: dict) -> None:
    if changes:
        atomic_write(path, (json.dumps(changes, indent=2) + "\n").encode(), 0o600)
    else:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------- scheduled maintenance

def run_command(*args: str, timeout: int = 60) -> str:
    """Run a program without a shell and return stdout; a non-zero exit raises ValueError."""
    result = subprocess.run(list(args), text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout)
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip() or "no output"
        raise ValueError(f"{' '.join(args[:3])} failed (exit {result.returncode}): {message}")
    return result.stdout


def midclt(method: str, *args, timeout: int = 60):
    """Call the TrueNAS middleware API; arguments are passed as JSON."""
    output = run_command(MIDCLT, "call", method, *(json.dumps(arg) for arg in args),
                         timeout=timeout)
    return json.loads(output)


def maintenance_blocker() -> str | None:
    """Why cleanup must wait now, or None when apps and Docker are idle.

    Any failure to ask the middleware raises, so the caller skips cleanup
    instead of assuming it is safe.
    """
    try:
        status = midclt("docker.status")["status"]
        if status != "RUNNING":
            return f"Docker is {status}"
        for job in midclt("core.get_jobs", [["state", "in", ["WAITING", "RUNNING"]]]):
            if str(job["method"]).startswith(BUSY_JOBS):
                return f"middleware job {job['method']} is {job['state'].lower()}"
        for app in midclt("app.query"):
            if app["state"] in BUSY_APP_STATES:
                return f"app {app['name']} is {app['state'].lower()}"
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
        raise ValueError(f"cannot confirm that apps are idle: {error}") from error
    return None


@contextlib.contextmanager
def run_lock(name: str):
    """Allow one cleanup run at a time; a second one gets ValueError instead of waiting."""
    path = Path("/run") / f"attic-{name}.lock"
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("another run is in progress") from error
        yield


def validate_schedule(config: dict) -> None:
    value = config.get("schedule")
    if not isinstance(value, str) or not CALENDAR.fullmatch(value):
        raise ValueError("schedule must be a systemd OnCalendar expression, "
                         'for example "Sun *-*-* 04:00:00" or "weekly"')


def validate_int(config: dict, key: str, low: int, high: int) -> None:
    if type(config.get(key)) is not int or not low <= config[key] <= high:
        raise ValueError(f"{key} must be an integer from {low} to {high}")


class Timer:
    """A runtime systemd service and timer pair in /run that `attic boot` restores.

    The timer is not Persistent, so neither install nor boot runs a missed cleanup;
    the first run happens at the next scheduled time.
    """

    def __init__(self, name: str, description: str, script: Path):
        self.name = name
        self.description = description
        self.script = script
        self.service = f"attic-{name}.service"
        self.timer = f"attic-{name}.timer"
        self.marker = f"# Managed by attic-config {name} v1\n"

    def paths(self) -> list[Path]:
        return [UNITS / self.service, UNITS / self.timer]

    def render(self, schedule: str) -> dict[Path, bytes]:
        if not SAFE_PATH.fullmatch(str(self.script)):
            raise ValueError(f"Unsupported characters in checkout path for a systemd unit: {self.script}")
        service = (self.marker + "[Unit]\n"
                   f"Description=attic-config {self.description}\n\n"
                   "[Service]\nType=oneshot\n"
                   f"ExecStart={PYTHON} -B {self.script} run\n"
                   f"SyslogIdentifier=attic-{self.name}\n"
                   "Nice=10\nIOSchedulingClass=idle\nTimeoutStartSec=3h\n")
        timer = (self.marker + "[Unit]\n"
                 f"Description=attic-config {self.description} schedule\n\n"
                 f"[Timer]\nOnCalendar={schedule}\n"
                 "Persistent=false\nRandomizedDelaySec=10min\n")
        return {UNITS / self.service: service.encode(), UNITS / self.timer: timer.encode()}

    def verify_owned(self) -> None:
        """Never replace or remove unrelated units that use our reserved names."""
        for path in self.paths():
            for parent in path.parents:
                if parent.exists() or parent.is_symlink():
                    secure_path(parent)
            if path.exists() or path.is_symlink():
                secure_path(path)
                if not path.read_text().startswith(self.marker):
                    raise ValueError(f"Refusing to overwrite an unmanaged file: {path}")
            persistent = PERSISTENT / path.name
            if persistent.exists() or persistent.is_symlink():
                raise ValueError(f"Conflicting persistent file: {persistent}")

    def install(self, schedule: str) -> None:
        """Write the units and (re)start only the timer; never start the cleanup itself."""
        try:
            run_command(SYSTEMD_ANALYZE, "calendar", schedule, timeout=30)
        except ValueError as error:
            raise ValueError(f"systemd rejects schedule {schedule!r}: {error}") from error
        self.verify_owned()
        secure_path(self.script)
        secure_path(self.script.parents[2] / "lib/attic_common.py")
        units = self.render(schedule)
        old = {path: path.read_bytes() if path.exists() else None for path in units}
        try:
            for path, data in units.items():
                if old[path] != data:
                    atomic_write(path, data)
            run_command(SYSTEMCTL, "daemon-reload", timeout=30)
            run_command(SYSTEMCTL, "restart", self.timer, timeout=30)
        except Exception:
            for path, data in old.items():
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, data)
            subprocess.run([SYSTEMCTL, "daemon-reload"], timeout=30, check=False)
            raise

    def uninstall(self) -> None:
        """Stop the timer and remove our units; a running cleanup finishes on its own."""
        self.verify_owned()
        if (UNITS / self.timer).exists():
            subprocess.run([SYSTEMCTL, "stop", self.timer], timeout=30, check=False,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for path in self.paths():
            path.unlink(missing_ok=True)
        run_command(SYSTEMCTL, "daemon-reload", timeout=30)

    def prop(self, unit: str, name: str) -> str:
        return run_command(SYSTEMCTL, "show", unit, f"--property={name}", "--value",
                           timeout=30).strip()

    def status(self) -> str:
        if sys.platform != "linux" or not Path(SYSTEMCTL).is_file():
            return "runtime unavailable (requires Linux/systemd)"
        if not (UNITS / self.timer).exists():
            return "not installed for this boot"
        line = (f"installed; timer={self.prop(self.timer, 'ActiveState')}; "
                f"next={self.prop(self.timer, 'NextElapseUSecRealtime') or '-'}")
        last = self.prop(self.service, "ExecMainExitTimestamp")
        if last:
            line += f"; last={last}; result={self.prop(self.service, 'Result')}"
        else:
            line += "; last=never"
        return line + f"\nlog: journalctl -t attic-{self.name}"
