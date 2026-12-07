#!/usr/bin/env python3
"""Weekly removal of unused Docker images on TrueNAS 25.10.7, through a systemd timer."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).absolute().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import attic_common as common  # noqa: E402

NAME = "docker-cleanup"
SUPPORTED = "25.10.7"
DOCKER = "/usr/bin/docker"
KEYS = {"schedule", "max_age_days"}
TIMER = common.Timer(NAME, "unused Docker image cleanup", Path(__file__).absolute())
CREATED = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)")
RECLAIMED = re.compile(r"^Total reclaimed space:\s*(.+)$", re.M)


def validate_config(config):
    if set(config) != KEYS:
        raise ValueError(f"Configuration must contain exactly: {', '.join(sorted(KEYS))}")
    common.validate_schedule(config)
    common.validate_int(config, "max_age_days", 1, 3650)


def docker(*args, timeout=120):
    return common.run_command(DOCKER, *args, timeout=timeout)


def parse_created(value):
    """Docker prints RFC 3339 with nanoseconds, which datetime cannot read directly."""
    match = CREATED.match(value.strip())
    if not match:
        raise ValueError(f"Unexpected image creation time: {value!r}")
    zone = "+00:00" if match.group(2) == "Z" else match.group(2)
    return datetime.fromisoformat(match.group(1) + zone)


def size_text(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000:
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1000
    return f"{size:.1f} TB"


def candidates(max_age_days, now=None):
    """Images the prune below would remove: no container uses them and they are old enough.

    Mirrors `docker image prune --all --filter until=...`: stopped containers
    count as users, and age is the image creation time, not the pull time.
    """
    now = now or datetime.now(timezone.utc)
    containers = docker("ps", "--all", "--quiet", "--no-trunc").split()
    used = set(docker("container", "inspect", "--format", "{{.Image}}", *containers).split()
               if containers else ())
    images = docker("image", "ls", "--quiet", "--no-trunc").split()
    result = []
    if not images:
        return result
    output = docker("image", "inspect", "--format",
                    "{{.Id}}|{{.Created}}|{{.Size}}|{{json .RepoTags}}", *sorted(set(images)))
    for line in output.splitlines():
        image, created, size, tags = line.split("|", 3)
        tags = ",".join(json.loads(tags) or [])
        if image in used or now - parse_created(created) < timedelta(days=max_age_days):
            continue
        result.append({"id": image, "created": created[:10], "size": int(size),
                       "tags": tags or "<none>"})
    return result


def run(dry_run=False):
    check_host(install=True)
    config = common.read_config(ROOT, NAME, validate_config)
    days = config["max_age_days"]
    with common.run_lock(NAME):
        blocker = common.maintenance_blocker()
        if blocker:
            print(f"Skipped: {blocker}. Nothing was removed.")
            return
        if dry_run:
            images = candidates(days)
            for image in images:
                print(f"would remove {image['tags']} ({image['id'][7:19]}, "
                      f"created {image['created']}, {size_text(image['size'])})")
            total = sum(image["size"] for image in images)
            print(f"Dry run: {len(images)} unused image(s) older than {days} days, "
                  f"up to {size_text(total)}; shared layers make the real figure smaller.")
            return
        output = docker("image", "prune", "--all", "--force",
                        "--filter", f"until={days * 24}h", timeout=3600)
        tags = [line.split(":", 1)[1].strip() for line in output.splitlines()
                if line.lower().startswith("untagged:") and "@" not in line]
        for tag in tags:
            print(f"removed {tag}")
        match = RECLAIMED.search(output)
        print(f"Removed unused images older than {days} days ({len(tags)} tag(s)); "
              f"reclaimed {match.group(1).strip() if match else 'unknown'}.")


def check_host(install=False):
    if sys.platform != "linux" or os.geteuid() != 0:
        raise ValueError("Run as root on Linux/TrueNAS, not on your workstation")
    if not common.UNITS.is_dir() or not Path(common.SYSTEMCTL).is_file():
        raise ValueError("A running systemd system manager is required")
    if install:
        version = common.truenas_version()
        if version != SUPPORTED:
            raise ValueError(f"Unsupported version: {version}; review compatibility first")
        for tool in (DOCKER, common.MIDCLT):
            if not Path(tool).is_file():
                raise ValueError(f"{tool} not found")


def install():
    check_host(install=True)
    config = common.read_config(ROOT, NAME, validate_config)
    TIMER.install(config["schedule"])
    print(f"Docker image cleanup scheduled: {config['schedule']}, "
          f"images unused and older than {config['max_age_days']} days.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    for name, help_text in (
        ("install", "Schedule the cleanup for this boot; nothing is removed now"),
        ("uninstall", "Remove the timer"),
        ("config", "Edit, validate and apply settings"),
        ("status", "Show the timer and the last run without changing the system"),
        ("boot", "Restore an enabled tweak after reboot"),
        ("apply", "Apply updated code and settings for an enabled tweak"),
    ):
        commands.add_parser(name, help=help_text)
    run_parser = commands.add_parser("run", help="Remove unused images now (used by the timer)")
    run_parser.add_argument("--dry-run", action="store_true",
                            help="Only list what would be removed")
    args = parser.parse_args(argv)
    if args.action is None:
        parser.print_help()
        return
    if args.action == "status":
        print(TIMER.status())
        return
    check_host()
    if args.action == "run":
        run(args.dry_run)
    elif args.action == "install":
        install()
    elif args.action == "uninstall":
        TIMER.uninstall()
        print("Docker image cleanup timer removed.")
    elif args.action == "config":
        check_host(install=True)
        enabled = NAME in common.read_enabled(ROOT)
        common.edit_config(ROOT, NAME, validate_config, apply=install if enabled else None)
    else:
        if NAME not in common.read_enabled(ROOT):
            raise ValueError(f"{NAME} is not enabled; use attic {NAME} install first")
        install()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"attic-{NAME}: {error}", file=sys.stderr)
        sys.exit(1)
