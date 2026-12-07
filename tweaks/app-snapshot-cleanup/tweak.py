#!/usr/bin/env python3
"""Weekly cleanup of TrueNAS app upgrade snapshots on 25.10.7; diagnostics only by default."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).absolute().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import attic_common as common  # noqa: E402

NAME = "app-snapshot-cleanup"
SUPPORTED = "25.10.7"
KEYS = {"schedule", "max_age_days", "keep", "delete"}
TIMER = common.Timer(NAME, "app upgrade snapshot cleanup", Path(__file__).absolute())
# app.upgrade in 25.10 names snapshots this way (plugins/apps/upgrade.py and utils.py).
HOSTPATH_PREFIX = "ix-app-upgrade-"
VERSION = re.compile(r"\d+(?:\.\d+)+")


def validate_config(config):
    if set(config) != KEYS:
        raise ValueError(f"Configuration must contain exactly: {', '.join(sorted(KEYS))}")
    common.validate_schedule(config)
    common.validate_int(config, "max_age_days", 1, 3650)
    common.validate_int(config, "keep", 1, 100)
    if type(config["delete"]) is not bool:
        raise ValueError("delete must be true or false")


def prop(snapshot, name):
    """Raw ZFS property; creation is epoch seconds, used is bytes. None when unknown."""
    try:
        return int(snapshot["properties"][name]["rawvalue"])
    except (KeyError, TypeError, ValueError):
        return None


def size_text(size):
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000:
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1000
    return f"{size:.1f} TB"


def classify(snapshot, apps, docker_ds):
    """Return (app, kind) for a snapshot taken by app.upgrade, otherwise None.

    rollback: <apps dataset>/app_mounts/<app>@<old version>, recursive; app.rollback
    restores it. hostpath: <dataset>@ix-app-upgrade-<app>-<old version>, taken only
    when "snapshot host paths" was ticked; Rollback never uses it.
    Every other snapshot (manual, periodic tasks, replication) is left alone.
    """
    dataset, name = snapshot["dataset"], snapshot["snapshot_name"]
    mounts = f"{docker_ds}/app_mounts/"
    if dataset.startswith(mounts):
        app = dataset[len(mounts):]
        if app in apps and VERSION.fullmatch(name) and name != apps[app]:
            return app, "rollback"
        return None
    if name.startswith(HOSTPATH_PREFIX):
        rest = name[len(HOSTPATH_PREFIX):]
        for app in sorted(apps, key=len, reverse=True):
            if rest.startswith(app + "-") and VERSION.fullmatch(rest[len(app) + 1:]):
                return app, "hostpath"
    return None


def plan(snapshots, apps, docker_ds, keep, max_age_days, now):
    """Keep the newest `keep` per app and dataset; delete the rest once older than the limit."""
    groups = {}
    children = {}
    for snapshot in snapshots:
        children.setdefault(snapshot["snapshot_name"], []).append(snapshot)
        found = classify(snapshot, apps, docker_ds)
        if found:
            groups.setdefault((*found, snapshot["dataset"]), []).append(snapshot)
    result = []
    for (app, kind, dataset), items in sorted(groups.items()):
        items.sort(key=lambda item: prop(item, "creation") or 0, reverse=True)
        for index, snapshot in enumerate(items):
            created = prop(snapshot, "creation")
            used = sum(prop(item, "used") or 0 for item in children[snapshot["snapshot_name"]]
                       if item["dataset"] == dataset or (kind == "rollback"
                                                         and item["dataset"].startswith(dataset + "/")))
            entry = {"id": snapshot["id"], "app": app, "kind": kind, "used": used,
                     "version": snapshot["snapshot_name"].rsplit("-", 1)[-1],
                     "created": created, "recursive": kind == "rollback"}
            if created is None:
                entry.update(action="keep", reason="creation time unknown")
            elif snapshot.get("holds"):
                entry.update(action="keep", reason="has a hold")
            elif index < keep:
                entry.update(action="keep", reason=f"one of the newest {keep}")
            elif (now - created) / 86400 < max_age_days:
                entry.update(action="keep", reason=f"younger than {max_age_days} days")
            else:
                entry.update(action="delete", reason=f"older than {max_age_days} days")
            result.append(entry)
    return result


def collect():
    """Read apps and upgrade snapshots through the middleware API."""
    docker_ds = common.midclt("docker.config")["dataset"]
    if not docker_ds:
        raise ValueError("Apps are not configured on any pool")
    apps = {app["name"]: app["version"] for app in common.midclt("app.query")}
    snapshots = common.midclt(
        "pool.snapshot.query",
        [["OR", [["dataset", "^", f"{docker_ds}/app_mounts/"],
                 ["snapshot_name", "^", HOSTPATH_PREFIX]]]],
        {"extra": {"holds": True}}, timeout=300)
    rollback = {app: set(common.midclt("app.rollback_versions", app)) for app in apps}
    return docker_ds, apps, snapshots, rollback


def describe(entry, rollback):
    created = (datetime.fromtimestamp(entry["created"], timezone.utc).strftime("%Y-%m-%d")
               if entry["created"] else "?")
    line = (f"{entry['action']:6} {entry['id']} [{entry['kind']}] {created}, "
            f"{size_text(entry['used'])}: {entry['reason']}")
    if entry["action"] == "delete" and entry["kind"] == "rollback" \
            and entry["version"] in rollback.get(entry["app"], ()):
        line += "; Rollback still offers this version, but would no longer restore its data"
    return line


def run(dry_run=False):
    check_host(install=True)
    config = common.read_config(ROOT, NAME, validate_config)
    with common.run_lock(NAME):
        blocker = common.maintenance_blocker()
        if blocker:
            print(f"Skipped: {blocker}. Nothing was deleted.")
            return
        docker_ds, apps, snapshots, rollback = collect()
        entries = plan(snapshots, apps, docker_ds, config["keep"], config["max_age_days"], time.time())
        print(f"Apps dataset {docker_ds}; {len(apps)} app(s); "
              f"{len(entries)} upgrade snapshot(s) found.")
        for entry in entries:
            print(describe(entry, rollback))
        doomed = [entry for entry in entries if entry["action"] == "delete"]
        total = sum(entry["used"] for entry in doomed)
        if dry_run or not config["delete"]:
            mode = "Dry run" if dry_run else "Diagnostic mode (delete=false)"
            print(f"{mode}: would delete {len(doomed)} snapshot(s), about {size_text(total)}. "
                  "Nothing was deleted.")
            return
        freed = deleted = 0
        for entry in doomed:
            # Recheck before each deletion: an upgrade or rollback may have started meanwhile.
            blocker = common.maintenance_blocker()
            if blocker:
                print(f"Stopped: {blocker}.")
                break
            common.midclt("pool.snapshot.delete", entry["id"], {"recursive": entry["recursive"]},
                          timeout=300)
            print(f"deleted {entry['id']}")
            deleted += 1
            freed += entry["used"]
        print(f"Deleted {deleted} of {len(doomed)} snapshot(s), about {size_text(freed)} freed.")


def check_host(install=False):
    if sys.platform != "linux" or os.geteuid() != 0:
        raise ValueError("Run as root on Linux/TrueNAS, not on your workstation")
    if not common.UNITS.is_dir() or not Path(common.SYSTEMCTL).is_file():
        raise ValueError("A running systemd system manager is required")
    if install:
        version = common.truenas_version()
        if version != SUPPORTED:
            raise ValueError(f"Unsupported version: {version}; review compatibility first")
        if not Path(common.MIDCLT).is_file():
            raise ValueError(f"{common.MIDCLT} not found")


def install():
    check_host(install=True)
    config = common.read_config(ROOT, NAME, validate_config)
    TIMER.install(config["schedule"])
    mode = "deletes" if config["delete"] else "diagnostics only, deletes nothing"
    print(f"App snapshot cleanup scheduled: {config['schedule']}, keep {config['keep']}, "
          f"older than {config['max_age_days']} days, {mode}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action")
    for name, help_text in (
        ("install", "Schedule the cleanup for this boot; nothing is deleted now"),
        ("uninstall", "Remove the timer"),
        ("config", "Edit, validate and apply settings"),
        ("status", "Show the timer and the last run without changing the system"),
        ("boot", "Restore an enabled tweak after reboot"),
        ("apply", "Apply updated code and settings for an enabled tweak"),
    ):
        commands.add_parser(name, help=help_text)
    run_parser = commands.add_parser(
        "run", help="Report and, with delete=true, delete old snapshots now (used by the timer)")
    run_parser.add_argument("--dry-run", action="store_true",
                            help="Only report, even when delete=true")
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
        print("App snapshot cleanup timer removed.")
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
