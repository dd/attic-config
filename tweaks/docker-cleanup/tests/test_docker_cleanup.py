"""Offline tests: Docker, systemd and the middleware are replaced; nothing is removed."""

import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("docker_cleanup", Path(__file__).parents[1] / "tweak.py")
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)

DEFAULTS = json.loads((Path(cleanup.__file__).with_name("config.json")).read_text())
NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)
PRUNE_OUTPUT = """Deleted Images:
untagged: nginx:1.25
untagged: nginx@sha256:abc
deleted: sha256:111
deleted: sha256:222

Total reclaimed space: 187.4MB
"""


class FakeDocker:
    """Answers the few docker CLI calls the tweak makes and records them."""

    def __init__(self):
        self.calls = []
        self.images = {
            "sha256:used": ("2025-01-01T00:00:00.123456789Z", 100, "app:old"),
            "sha256:stopped": ("2025-01-01T00:00:00Z", 100, "stopped:old"),
            "sha256:old": ("2025-06-01T10:00:00.5+02:00", 5_000_000, "nginx:1.25"),
            "sha256:new": ("2026-12-01T00:00:00Z", 100, "nginx:1.27"),
            "sha256:dangling": ("2024-01-01T00:00:00Z", 100, ""),
        }

    def __call__(self, *args, timeout=120):
        self.calls.append(args)
        if args[:1] == ("ps",):
            return "c1\nc2\n"
        if args[:2] == ("container", "inspect"):
            return "sha256:used\nsha256:stopped\n"
        if args[:2] == ("image", "ls"):
            return "\n".join(self.images) + "\n"
        if args[:2] == ("image", "inspect"):
            return "".join(f"{key}|{created}|{size}|{json.dumps([tags] if tags else None)}\n"
                           for key, (created, size, tags) in self.images.items())
        if args[:2] == ("image", "prune"):
            return PRUNE_OUTPUT
        raise AssertionError(f"unexpected docker call {args}")


class ConfigTests(unittest.TestCase):
    def test_versioned_defaults_are_valid(self):
        cleanup.validate_config(DEFAULTS)
        self.assertEqual(DEFAULTS["max_age_days"], 30)

    def test_config_rejects_bad_values(self):
        for change in ({"max_age_days": 0}, {"max_age_days": True}, {"schedule": ""},
                       {"keep": 3}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cleanup.validate_config({**DEFAULTS, **change})

    def test_created_time_with_nanoseconds_and_offsets(self):
        self.assertEqual(cleanup.parse_created("2025-06-01T10:00:00.123456789+02:00"),
                         datetime(2025, 6, 1, 8, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            cleanup.parse_created("yesterday")


class RunTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        self.docker = FakeDocker()
        patch.object(cleanup, "docker", side_effect=self.docker).start()
        patch.object(cleanup, "check_host").start()
        patch.object(cleanup.common, "read_config", return_value=dict(DEFAULTS)).start()
        patch.object(cleanup.common, "run_lock", return_value=contextlib.nullcontext()).start()
        self.blocker = patch.object(cleanup.common, "maintenance_blocker", return_value=None).start()

    def run_tweak(self, dry_run):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cleanup.run(dry_run)
        return output.getvalue()

    def test_candidates_skip_images_of_any_container_and_new_images(self):
        """Running and stopped containers keep their images; age uses the image date."""
        images = cleanup.candidates(30, now=NOW)
        self.assertEqual([image["id"] for image in images], ["sha256:old", "sha256:dangling"])

    def test_dry_run_lists_and_removes_nothing(self):
        text = self.run_tweak(dry_run=True)
        self.assertIn("would remove nginx:1.25", text)
        self.assertNotIn("nginx:1.27", text)
        self.assertFalse(any(call[:2] == ("image", "prune") for call in self.docker.calls))

    def test_run_prunes_only_unused_images_by_age(self):
        """Only images, never containers, volumes, networks or build cache."""
        text = self.run_tweak(dry_run=False)
        prunes = [call for call in self.docker.calls if "prune" in call]
        self.assertEqual(prunes, [("image", "prune", "--all", "--force", "--filter", "until=720h")])
        self.assertIn("removed nginx:1.25", text)
        self.assertIn("reclaimed 187.4MB", text)

    def test_busy_apps_skip_cleanup(self):
        self.blocker.return_value = "middleware job app.upgrade is running"
        text = self.run_tweak(dry_run=False)
        self.assertIn("Skipped", text)
        self.assertEqual(self.docker.calls, [])

    def test_unconfirmed_safety_is_an_error(self):
        self.blocker.side_effect = ValueError("cannot confirm that apps are idle")
        with self.assertRaises(ValueError):
            self.run_tweak(dry_run=False)
        self.assertEqual(self.docker.calls, [])


class CliTests(unittest.TestCase):
    def test_help_changes_nothing(self):
        with patch.object(cleanup, "check_host") as host, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            cleanup.main([])
        host.assert_not_called()
        self.assertIn("run", output.getvalue())

    def test_run_accepts_dry_run(self):
        with patch.object(cleanup, "check_host"), patch.object(cleanup, "run") as run:
            cleanup.main(["run", "--dry-run"])
        run.assert_called_once_with(True)

    def test_install_needs_truenas(self):
        with patch.object(cleanup.sys, "platform", "darwin"):
            with self.assertRaisesRegex(ValueError, "TrueNAS"):
                cleanup.main(["install"])


if __name__ == "__main__":
    unittest.main()
