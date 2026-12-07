"""Offline tests: the middleware is replaced by a fake; no snapshot is deleted."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("app_snapshots", Path(__file__).parents[1] / "tweak.py")
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)

DEFAULTS = json.loads((Path(cleanup.__file__).with_name("config.json")).read_text())
DAY = 86400
NOW = 1000 * DAY
DS = "rift/ix-apps"
APPS = {"immich": "1.5.0", "home-assistant": "2.0.0"}


def snap(dataset, name, age_days, used=1000, holds=None):
    return {"id": f"{dataset}@{name}", "dataset": dataset, "snapshot_name": name,
            "holds": holds or {},
            "properties": {"creation": {"rawvalue": str(NOW - age_days * DAY)},
                           "used": {"rawvalue": str(used)}}}


def rollback(app, version, age_days, **kwargs):
    return snap(f"{DS}/app_mounts/{app}", version, age_days, **kwargs)


def by_id(entries):
    return {entry["id"]: entry for entry in entries}


class ConfigTests(unittest.TestCase):
    def test_defaults_are_valid_and_only_diagnose(self):
        cleanup.validate_config(DEFAULTS)
        self.assertIs(DEFAULTS["delete"], False)
        self.assertEqual((DEFAULTS["keep"], DEFAULTS["max_age_days"]), (3, 30))

    def test_config_rejects_bad_values(self):
        for change in ({"keep": 0}, {"keep": "3"}, {"delete": "yes"}, {"max_age_days": 0}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cleanup.validate_config({**DEFAULTS, **change})


class PlanTests(unittest.TestCase):
    def plan(self, snapshots, keep=3, max_age=30):
        return by_id(cleanup.plan(snapshots, APPS, DS, keep, max_age, NOW))

    def test_keeps_newest_three_and_deletes_only_old_ones(self):
        snapshots = [rollback("immich", f"1.{minor}.0", age)
                     for minor, age in ((0, 200), (1, 100), (2, 60), (3, 40), (4, 20))]
        snapshots.append(rollback("immich", "0.9.0", 10))  # young, though not among the newest
        plan = self.plan(snapshots)
        actions = {key.split("@")[1]: entry["action"] for key, entry in plan.items()}
        self.assertEqual(actions, {"0.9.0": "keep", "1.4.0": "keep", "1.3.0": "keep",
                                   "1.2.0": "delete", "1.1.0": "delete", "1.0.0": "delete"})
        self.assertTrue(all(entry["recursive"] for entry in plan.values()))

    def test_young_points_beyond_keep_stay(self):
        snapshots = [rollback("immich", f"1.{minor}.0", minor + 1) for minor in range(5)]
        self.assertFalse(any(e["action"] == "delete" for e in self.plan(snapshots).values()))

    def test_other_snapshots_are_never_touched(self):
        """Manual, periodic, current-version and unknown-app snapshots are not upgrade points."""
        old = 400
        snapshots = [
            rollback("immich", "manual-before-migration", old),
            rollback("immich", "auto-2025-01-01_00-00", old),
            rollback("immich", "1.5.0", old),  # current version
            rollback("removed-app", "1.0.0", old),
            snap(f"{DS}/app_mounts/immich/library", "1.0.0", old),  # child of a recursive snapshot
            snap("rift/media", "ix-app-upgrade-unknown-1.0.0", old),
            snap("rift/media", "auto-daily-2025-01-01", old),
            snap("boot-pool/ROOT/25.10.7", "pristine", old),
        ]
        self.assertEqual(self.plan(snapshots, keep=1), {})

    def test_hostpath_snapshots_grouped_per_dataset(self):
        """Hyphenated app names are matched against the installed apps."""
        snapshots = [snap("rift/ha", f"ix-app-upgrade-home-assistant-{v}", age)
                     for v, age in (("1.0.0", 90), ("1.1.0", 60))]
        snapshots.append(snap("rift/ha2", "ix-app-upgrade-home-assistant-1.0.0", 90))
        plan = self.plan(snapshots, keep=1)
        self.assertEqual(plan["rift/ha@ix-app-upgrade-home-assistant-1.0.0"]["action"], "delete")
        self.assertEqual(plan["rift/ha@ix-app-upgrade-home-assistant-1.1.0"]["action"], "keep")
        self.assertEqual(plan["rift/ha2@ix-app-upgrade-home-assistant-1.0.0"]["action"], "keep")
        self.assertFalse(plan["rift/ha@ix-app-upgrade-home-assistant-1.0.0"]["recursive"])
        self.assertEqual(plan["rift/ha@ix-app-upgrade-home-assistant-1.0.0"]["app"], "home-assistant")

    def test_held_or_undated_snapshots_stay(self):
        held = rollback("immich", "1.0.0", 400, holds={"truenas": 1})
        undated = rollback("immich", "1.1.0", 400)
        undated["properties"] = {}
        plan = self.plan([held, undated], keep=1)
        self.assertEqual({e["action"] for e in plan.values()}, {"keep"})

    def test_size_includes_recursive_children(self):
        snapshots = [rollback("immich", "1.0.0", 400, used=100),
                     snap(f"{DS}/app_mounts/immich/db", "1.0.0", 400, used=50),
                     rollback("immich", "1.1.0", 1)]
        self.assertEqual(self.plan(snapshots, keep=1)[f"{DS}/app_mounts/immich@1.0.0"]["used"], 150)


class FakeMiddleware:
    def __init__(self, snapshots):
        self.snapshots = snapshots
        self.deleted = []

    def __call__(self, method, *args, timeout=60):
        if method == "docker.config":
            return {"dataset": DS}
        if method == "app.query":
            return [{"name": name, "version": version, "state": "RUNNING"}
                    for name, version in APPS.items()]
        if method == "pool.snapshot.query":
            return self.snapshots
        if method == "app.rollback_versions":
            return ["1.0.0", "1.1.0"] if args[0] == "immich" else []
        if method == "pool.snapshot.delete":
            self.deleted.append(args)
            return True
        raise AssertionError(f"unexpected call {method}")


class RunTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        self.middleware = FakeMiddleware([rollback("immich", "1.0.0", 400),
                                          rollback("immich", "1.1.0", 300),
                                          rollback("immich", "1.2.0", 200),
                                          rollback("immich", "1.3.0", 100)])
        patch.object(cleanup.common, "midclt", side_effect=self.middleware).start()
        patch.object(cleanup, "check_host").start()
        patch.object(cleanup.time, "time", return_value=NOW).start()
        patch.object(cleanup.common, "run_lock", return_value=contextlib.nullcontext()).start()
        self.blocker = patch.object(cleanup.common, "maintenance_blocker", return_value=None).start()
        self.config = patch.object(cleanup.common, "read_config", return_value=dict(DEFAULTS)).start()

    def run_tweak(self, dry_run=False):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cleanup.run(dry_run)
        return output.getvalue()

    def test_default_mode_only_reports(self):
        text = self.run_tweak()
        self.assertIn("Diagnostic mode", text)
        self.assertIn("would delete 1 snapshot", text)
        self.assertIn("Rollback still offers this version", text)
        self.assertEqual(self.middleware.deleted, [])

    def test_dry_run_never_deletes_even_when_enabled(self):
        self.config.return_value = {**DEFAULTS, "delete": True}
        self.assertIn("Dry run", self.run_tweak(dry_run=True))
        self.assertEqual(self.middleware.deleted, [])

    def test_enabled_run_deletes_recursively_through_the_api(self):
        self.config.return_value = {**DEFAULTS, "delete": True}
        text = self.run_tweak()
        self.assertEqual(self.middleware.deleted,
                         [(f"{DS}/app_mounts/immich@1.0.0", {"recursive": True})])
        self.assertIn("Deleted 1 of 1", text)

    def test_busy_apps_skip_cleanup(self):
        self.config.return_value = {**DEFAULTS, "delete": True}
        self.blocker.return_value = "middleware job app.rollback is running"
        self.assertIn("Skipped", self.run_tweak())
        self.assertEqual(self.middleware.deleted, [])

    def test_upgrade_started_midway_stops_deletion(self):
        self.config.return_value = {**DEFAULTS, "delete": True}
        self.blocker.side_effect = [None, "middleware job app.upgrade is running"]
        self.assertIn("Stopped", self.run_tweak())
        self.assertEqual(self.middleware.deleted, [])


class CliTests(unittest.TestCase):
    def test_help_changes_nothing(self):
        with patch.object(cleanup, "check_host") as host, \
                contextlib.redirect_stdout(io.StringIO()):
            cleanup.main([])
        host.assert_not_called()

    def test_run_accepts_dry_run(self):
        with patch.object(cleanup, "check_host"), patch.object(cleanup, "run") as run:
            cleanup.main(["run", "--dry-run"])
        run.assert_called_once_with(True)


if __name__ == "__main__":
    unittest.main()
