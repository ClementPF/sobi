import fcntl
import importlib.util
import json
import logging
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    "deploy", Path(__file__).resolve().parents[1] / "deploy.py"
)
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

TARGET = "a" * 40
PREVIOUS = "b" * 40
OLD_IMAGES = {"api": "sha256:" + "1" * 64, "web": "sha256:" + "2" * 64}
NEW_IMAGES = {"api": "sha256:" + "3" * 64, "web": "sha256:" + "4" * 64}


class DeployTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {
            key: "" for key in (
                "NTFY_URL", "NTFY_TOPIC_URL", "NTFY_TOPIC", "NTFY_SERVER",
                "NTFY_BASE_URL", "NTFY_TOKEN",
            )
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.argv = ["--repo", str(self.repo), "--state-dir", str(self.state)]
        self.logger = Mock(spec=logging.Logger)
        self.deployer = deploy.Deployer(deploy.parse_args(self.argv), self.logger)
        self.marker = self.state / "deployed-commit"
        self.marker.write_text(PREVIOUS + "\n")
        self.calls = []
        self.dirty = False
        self.branch = "master"
        self.health = "healthy"
        self.failure = None
        self.dump = b"PGDMP-test-backup"
        self.expected_marker = PREVIOUS
        self.images = dict(OLD_IMAGES)
        self.new_images = None
        self.statuses = "db: Up (healthy)\napi: Up (healthy)\nweb: Up (healthy)"
        self.service_logs = {}
        self.probe_failure = False
        self.daemon_down = False
        self.docker_starts = False
        self.clock = 0.0

        def sleep(seconds):
            self.clock += seconds

        for name, fake in (("sleep", sleep), ("monotonic", lambda: self.clock)):
            patcher = patch.object(deploy.time, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.runner = patch.object(self.deployer, "run", side_effect=self.run_command)
        self.runner.start()
        self.addCleanup(self.runner.stop)

    def run_command(self, command, **kwargs):
        self.calls.append(command)
        if self.failure and self.failure in command:
            raise deploy.DeploymentError("simulated command failure")
        if self.daemon_down and command[0] == "docker":
            error = deploy.DeploymentError(f"{command[0]} {command[1]} failed (exit 1)")
            error.details = "Cannot connect to the Docker daemon"
            raise error
        if command[0] == "open":
            if self.docker_starts:
                self.daemon_down = False
            return ""
        if command[:2] == ["du", "-sk"]:
            self.assertFalse(kwargs["check"])
            self.assertEqual(kwargs["timeout"], deploy.DU_TIMEOUT)
            path = command[-1]
            if path.endswith("Library/Developer"):
                raise deploy.DeploymentError("du -sk timed out")
            size = 9000000 if path.endswith("Library/Caches") else 100
            return f"{size}\t{path}"
        if "--format" in command and "ps" in command:
            return self.statuses
        if "logs" in command and "--tail" in command and "40" in command:
            if self.probe_failure:
                raise deploy.DeploymentError("simulated probe failure")
            return self.service_logs.get(command[-1], "")
        if command[:2] in (["df", "-h"], ["docker", "system"]) or "--entrypoint" in command:
            if self.probe_failure:
                raise deploy.DeploymentError("simulated probe failure")
            return "Filesystem Size Used Avail Use%\n/dev/disk 100G 100G 0 100%"
        if command[0] == "git":
            if command[1] == "status":
                return "?? local-file" if self.dirty else ""
            if command[1] == "symbolic-ref":
                return self.branch
            if command[1] == "rev-parse":
                return TARGET
        if "pg_dump" in command:
            kwargs["stdout"].write(self.dump)
        if "pg_restore" in command:
            self.assertEqual(kwargs["stdin"].read(), self.dump)
        if "up" in command and self.new_images is not None:
            self.images = dict(self.new_images)
        if "ps" in command:
            return "container-" + command[-1]
        if command[:2] == ["docker", "inspect"]:
            if "{{.Image}}" in command:
                return self.images[command[-1].removeprefix("container-")]
            # The success marker must still be old while health is checked.
            if self.expected_marker is None:
                self.assertFalse(self.marker.exists())
            else:
                self.assertEqual(self.marker.read_text().strip(), self.expected_marker)
            return self.health
        return ""

    def enable_notifications(self, images=None):
        self.deployer.notifier = Mock(spec=deploy.NtfyNotifier)
        self.deployer.notifier.send.return_value = True
        self.new_images = dict(NEW_IMAGES if images is None else images)
        return self.deployer.notifier

    def test_notifies_changed_frontend_and_backend_only_after_success(self):
        notifier = self.enable_notifications()

        def send(notification):
            self.assertEqual(self.marker.read_text().strip(), TARGET)
            self.assertEqual(notification, {"commit": TARGET, "components": NEW_IMAGES})
            return True

        notifier.send.side_effect = send
        self.deployer.deploy()
        notifier.send.assert_called_once()
        self.assertEqual(json.loads((self.state / "deployed-images.json").read_text()), NEW_IMAGES)
        self.assertFalse(list((self.state / "notifications").glob("*.json")))

    def test_notifies_frontend_only_when_backend_image_is_unchanged(self):
        notifier = self.enable_notifications({**OLD_IMAGES, "web": NEW_IMAGES["web"]})
        self.deployer.deploy()
        notifier.send.assert_called_once_with({
            "commit": TARGET, "components": {"web": NEW_IMAGES["web"]},
        })

    def test_notifies_backend_only_when_frontend_image_is_unchanged(self):
        notifier = self.enable_notifications({**OLD_IMAGES, "api": NEW_IMAGES["api"]})
        self.deployer.deploy()
        notifier.send.assert_called_once_with({
            "commit": TARGET, "components": {"api": NEW_IMAGES["api"]},
        })

    def test_unchanged_images_do_not_send_version_notifications(self):
        notifier = self.enable_notifications(OLD_IMAGES)
        self.deployer.deploy()
        notifier.send.assert_not_called()
        self.assertEqual(self.marker.read_text().strip(), TARGET)

    def test_disabled_notifications_do_not_inspect_images_or_send_requests(self):
        with patch.object(deploy, "build_opener") as opener:
            self.deployer.deploy()
        opener.assert_not_called()
        self.assertFalse(any("{{.Image}}" in command for command in self.calls))

    def test_notification_failure_retries_on_noop_poll_without_redeploying(self):
        notifier = self.enable_notifications()
        notifier.send.return_value = False
        self.deployer.deploy()
        self.assertEqual(self.marker.read_text().strip(), TARGET)
        pending = self.state / "notifications" / f"{TARGET}.json"
        self.assertEqual(json.loads(pending.read_text())["components"], NEW_IMAGES)
        self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(pending.parent.stat().st_mode), 0o700)
        self.calls.clear()
        notifier.send.reset_mock()
        notifier.send.return_value = True
        self.deployer.deploy()
        notifier.send.assert_called_once()
        self.assertFalse(pending.exists())
        self.assertFalse(any("build" in command or "up" in command for command in self.calls))

    def test_failed_deployment_never_sends_success_notification(self):
        notifier = self.enable_notifications()
        for stage in ("build", "pg_dump", "pg_restore", "up", "inspect"):
            with self.subTest(stage=stage):
                self.failure = stage
                with self.assertRaises(deploy.DeploymentError):
                    self.deployer.deploy()
                notifier.send.assert_not_called()
                self.assertEqual(self.marker.read_text().strip(), PREVIOUS)

    def test_health_failure_then_retry_keeps_last_successful_image_baseline(self):
        notifier = self.enable_notifications()
        self.health = "unhealthy"
        with self.assertRaises(deploy.DeploymentError):
            self.deployer.deploy()
        notifier.send.assert_not_called()
        self.assertEqual(self.images, NEW_IMAGES)
        self.assertEqual(json.loads((self.state / "deployed-images.json").read_text()), OLD_IMAGES)
        self.health = "healthy"
        self.deployer.deploy()
        notifier.send.assert_called_once_with({"commit": TARGET, "components": NEW_IMAGES})

    def test_broken_notification_state_cannot_fail_a_healthy_deployment(self):
        notifier = self.enable_notifications()
        (self.state / "deployed-images.json").write_text("invalid json")
        self.deployer.deploy()
        self.assertEqual(self.marker.read_text().strip(), TARGET)
        notifier.send.assert_not_called()
        self.logger.warning.assert_called()

    def test_notification_queue_write_failure_cannot_fail_a_healthy_deployment(self):
        notifier = self.enable_notifications()
        (self.state / "deployed-images.json").write_text(json.dumps(OLD_IMAGES))
        with patch.object(self.deployer, "write_json", side_effect=OSError("disk full")):
            self.deployer.deploy()
        self.assertEqual(self.marker.read_text().strip(), TARGET)
        notifier.send.assert_not_called()
        self.logger.warning.assert_called()

    def test_corrupt_pending_notification_is_logged_without_redeploying(self):
        notifier = self.enable_notifications()
        self.marker.write_text(TARGET + "\n")
        outbox = self.state / "notifications"
        outbox.mkdir()
        (outbox / "invalid.json").write_text("[]")
        self.deployer.deploy()
        notifier.send.assert_not_called()
        self.logger.warning.assert_called()
        self.assertFalse(any("up" in command for command in self.calls))

    def test_corrupt_queue_entry_does_not_block_other_successful_notifications(self):
        notifier = self.enable_notifications()
        self.marker.write_text(TARGET + "\n")
        outbox = self.state / "notifications"
        outbox.mkdir()
        (outbox / "000-invalid.json").write_text("[]")
        (outbox / f"{TARGET}.json").write_text(json.dumps({
            "commit": TARGET, "components": NEW_IMAGES,
        }))
        self.deployer.deploy()
        notifier.send.assert_called_once_with({"commit": TARGET, "components": NEW_IMAGES})
        self.assertFalse((outbox / f"{TARGET}.json").exists())

    def index(self, token):
        return next(i for i, command in enumerate(self.calls) if token in command)

    def test_success_orders_backup_before_restart_and_marker_after_health(self):
        self.deployer.deploy()
        self.assertEqual(self.marker.read_text().strip(), TARGET)
        self.assertLess(self.index("build"), self.index("pg_dump"))
        self.assertLess(self.index("pg_dump"), self.index("pg_restore"))
        self.assertLess(self.index("pg_restore"), self.index("up"))
        self.assertLess(self.index("up"), self.index("inspect"))
        self.assertEqual(len(list((self.state / "backups").glob("*.dump"))), 1)
        up = self.calls[self.index("up")]
        for flag in ("--no-deps", "--no-build", "--wait"):
            self.assertIn(flag, up)
        self.assertNotIn("down", [arg for command in self.calls for arg in command])

    def test_successful_commit_skips_build_and_backup(self):
        self.marker.write_text(TARGET + "\n")
        self.deployer.deploy()
        self.assertFalse(any("build" in command for command in self.calls))
        self.assertFalse((self.state / "backups").exists())

    def request_restart(self, token="2026-12-11-1"):
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / deploy.RESTART_REQUEST).write_text(token + "\n")

    def restart_calls(self):
        return [command for command in self.calls if "--force-recreate" in command]

    def test_restart_request_recreates_stack_once_even_when_already_deployed(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_restart()
        self.deployer.deploy()
        self.deployer.deploy()
        restarts = self.restart_calls()
        self.assertEqual(len(restarts), 1)
        self.assertEqual(restarts[0][-3:], ["db", "api", "web"])
        self.assertIn("--no-build", restarts[0])
        self.assertTrue(any("logs" in command for command in self.calls))
        self.assertEqual((self.state / "restart-handled").read_text().strip(), "2026-12-11-1")
        notifier.send_message.assert_called_once()
        self.assertIn("healthy", notifier.send_message.call_args.args[1])
        self.assertFalse(any("build" in command for command in self.calls))

    def test_new_restart_token_restarts_again(self):
        self.marker.write_text(TARGET + "\n")
        self.request_restart("one")
        self.deployer.deploy()
        self.request_restart("two")
        self.deployer.deploy()
        self.assertEqual(len(self.restart_calls()), 2)

    def test_failed_restart_is_not_retried_and_deployment_continues(self):
        self.request_restart()
        self.failure = "--force-recreate"
        self.deployer.deploy()
        self.failure = None
        self.marker.write_text(TARGET + "\n")
        self.deployer.deploy()
        self.assertEqual(len(self.restart_calls()), 1)
        self.assertEqual(self.logger.error.call_count, 2)
        self.assertTrue(any("build" in command for command in self.calls))

    def test_restart_prunes_only_rebuildable_data_before_recreating(self):
        self.marker.write_text(TARGET + "\n")
        self.request_restart()
        self.deployer.deploy()
        prunes = [command for command in self.calls if "prune" in command]
        self.assertEqual(prunes, [
            ["docker", "image", "prune", "--force"],
            ["docker", "builder", "prune", "--force"],
        ])
        self.assertLess(
            self.calls.index(prunes[-1]), self.calls.index(self.restart_calls()[0])
        )
        self.assertFalse(any("volume" in command or "--all" in command and "prune" in command
                             for command in self.calls))

    def test_prune_failure_does_not_block_restart(self):
        self.marker.write_text(TARGET + "\n")
        self.request_restart()
        self.failure = "prune"
        self.deployer.deploy()
        self.assertEqual(len(self.restart_calls()), 1)

    def test_failed_restart_sends_diagnostics_for_unhealthy_services(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_restart()
        self.failure = "--force-recreate"
        self.statuses = (
            "db: Up 3 minutes (healthy)\n"
            "api: Exited (1) 2 minutes ago\n"
            "web: Up 3 minutes (healthy)"
        )
        self.service_logs = {"api": "boot\n" * 2000 + "ENOSPC: no space left on device"}
        self.deployer.deploy()
        title, body = notifier.send_message.call_args.args
        self.assertEqual(title, "Sobi restart 2026-12-11-1 failed")
        self.assertIn("api: Exited (1)", body)
        self.assertIn("APFS volumes (one shared disk):", body)
        self.assertNotIn("0.0G", body)
        self.assertIn("Docker disk:", body)
        self.assertIn("api logs:", body)
        self.assertTrue(body.rstrip().endswith("ENOSPC: no space left on device"))
        self.assertNotIn("db logs:", body)
        self.assertLessEqual(len(body), deploy.NTFY_BODY_LIMIT)

    def test_daemon_down_reports_disk_hogs_and_docker_error_only(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_restart()
        self.daemon_down = True
        self.deployer.deploy()
        title, body = notifier.send_message.call_args.args
        self.assertEqual(title, "Sobi restart 2026-12-11-1 failed")
        self.assertIn("Cannot connect to the Docker daemon", body)
        self.assertIn("APFS volumes (one shared disk):", body)
        self.assertIn("Swap: ", body)
        self.assertIn("Time Machine: ", body)
        self.assertNotIn("logs:", body)
        self.assertFalse(any(deploy.DISK_PROBE_IMAGE in command for command in self.calls))
        self.assertTrue(any(command[:2] == ["df", "-h"] and "/System/Volumes/VM" in command
                            for command in self.calls))

    def test_folder_sizes_list_timeouts_first_then_largest(self):
        home = Path.home()
        report = self.deployer.folder_sizes([
            home / "Library/Caches", home / "Library/Developer", home, self.root / "missing",
        ])
        lines = report.splitlines()
        self.assertEqual(lines[0].split(), [f">{deploy.DU_TIMEOUT}s", "~/Library/Developer"])
        self.assertEqual(lines[1].split(), ["8.6G", "~/Library/Caches"])
        self.assertEqual(len(lines), 2)
        self.assertNotIn("missing", report)

    def test_starts_docker_desktop_and_waits_before_restarting(self):
        self.marker.write_text(TARGET + "\n")
        self.request_restart()
        self.daemon_down = True
        self.docker_starts = True
        self.deployer.deploy()
        commands = [command[:2] for command in self.calls]
        opened = commands.index(["open", "-g"])
        self.assertEqual(self.calls[opened], ["open", "-g", "-a", "Docker"])
        self.assertLess(opened, commands.index(["docker", "image"]))
        self.assertEqual(len(self.restart_calls()), 1)
        self.assertEqual(self.clock, 5)

    def test_docker_desktop_start_gives_up_after_timeout(self):
        self.marker.write_text(TARGET + "\n")
        self.request_restart()
        self.daemon_down = True
        self.deployer.deploy()
        self.assertGreaterEqual(self.clock, deploy.DOCKER_START_TIMEOUT)
        self.assertLess(self.clock, deploy.DOCKER_START_TIMEOUT + 10)
        self.assertTrue(any("did not start" in str(call)
                            for call in self.logger.error.call_args_list))

    def test_diagnostics_survive_failing_probes(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_restart()
        self.failure = "--force-recreate"
        self.probe_failure = True
        self.deployer.deploy()
        body = notifier.send_message.call_args.args[1]
        self.assertIn("simulated probe failure", body)
        self.assertLessEqual(len(body), deploy.NTFY_BODY_LIMIT)

    def test_restart_stops_db_and_clears_empty_lock_before_recreating(self):
        self.marker.write_text(TARGET + "\n")
        self.request_restart()
        self.deployer.deploy()
        stop = next(i for i, c in enumerate(self.calls) if c[-2:] == ["stop", "db"])
        clear = next(i for i, c in enumerate(self.calls) if deploy.CLEAR_STALE_PG_LOCK in c)
        recreate = self.calls.index(self.restart_calls()[0])
        self.assertLess(stop, clear)
        self.assertLess(clear, recreate)
        self.assertEqual(
            self.calls[clear][-5:], ["--entrypoint", "sh", "db", "-c", deploy.CLEAR_STALE_PG_LOCK]
        )
        self.assertIn("--no-deps", self.calls[clear])

    def test_lock_cleanup_failure_does_not_block_restart(self):
        self.marker.write_text(TARGET + "\n")
        self.request_restart()
        self.failure = "--entrypoint"
        self.deployer.deploy()
        self.assertEqual(len(self.restart_calls()), 1)

    def test_clear_stale_lock_script_removes_only_lock_files_without_a_pid(self):
        def run_script(name, content):
            data = self.root / f"pgdata-{name}"
            data.mkdir()
            (data / "PG_VERSION").write_bytes(b"17\n")
            if content is not None:
                (data / "postmaster.pid").write_bytes(content)
            output = subprocess.run(
                ["sh", "-c", deploy.CLEAR_STALE_PG_LOCK], env={"PGDATA": str(data)},
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertTrue((data / "PG_VERSION").exists())
            return output, (data / "postmaster.pid").exists()

        # A crash on a full disk leaves NUL bytes: Postgres reports bogus data "".
        for name, content in (
            ("nul", b"\0" * 64), ("empty", b""), ("blank", b"\n\n"), ("junk", b"abc\n"),
        ):
            output, lock_exists = run_script(name, content)
            self.assertIn("Removed postmaster.pid without a valid PID", output, name)
            self.assertFalse(lock_exists, name)
        output, lock_exists = run_script(
            "valid", b"123\n/var/lib/postgresql/data\n1765420000\n5432\n"
        )
        self.assertIn("Kept postmaster.pid with PID 123", output)
        self.assertTrue(lock_exists)
        output, lock_exists = run_script("missing", None)
        self.assertIn("No postmaster.pid", output)
        self.assertFalse(lock_exists)

    def test_failed_restart_report_includes_lock_cleanup_output(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_restart()
        self.failure = "--force-recreate"
        self.deployer.deploy()
        body = notifier.send_message.call_args.args[1]
        self.assertIn("Postgres lock cleanup:", body)
        self.assertLess(body.index("Postgres lock cleanup:"), body.index("APFS volumes"))

    def request_status(self, token="status-1"):
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / deploy.STATUS_REQUEST).write_text(token + "\n")

    def test_status_request_reports_once_without_restarting(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_status()
        self.deployer.deploy()
        self.deployer.deploy()
        notifier.send_message.assert_called_once()
        title, body = notifier.send_message.call_args.args
        self.assertEqual(title, "Sobi status status-1")
        self.assertIn("Containers:", body)
        self.assertIn("SSH (Remote Login) port 22: open", body)
        self.assertFalse(self.restart_calls())
        self.assertFalse(any(c[-2:] == ["stop", "db"] for c in self.calls))
        self.assertFalse(any("prune" in c for c in self.calls))
        self.assertIn(["nc", "-z", "-G", "3", "127.0.0.1", "22"], self.calls)
        self.assertEqual((self.state / "status-handled").read_text().strip(), "status-1")

    def test_status_reports_closed_ssh_and_lan_ip(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_status()
        self.failure = "nc"
        original = self.run_command

        def with_ip(command, **kwargs):
            if command[:2] == ["ipconfig", "getifaddr"] and command[-1] == "en0":
                self.calls.append(command)
                return "192.168.1.16"
            return original(command, **kwargs)

        self.deployer.run.side_effect = with_ip
        self.deployer.deploy()
        body = notifier.send_message.call_args.args[1]
        self.assertIn("SSH (Remote Login) port 22: closed", body)
        self.assertIn("LAN IP: 192.168.1.16", body)

    def test_restart_and_status_tokens_are_independent(self):
        self.marker.write_text(TARGET + "\n")
        notifier = self.enable_notifications()
        self.request_restart()
        self.deployer.deploy()
        self.assertEqual(len(self.restart_calls()), 1)
        self.request_status()
        self.deployer.deploy()
        self.assertEqual(len(self.restart_calls()), 1)
        titles = [call.args[0] for call in notifier.send_message.call_args_list]
        self.assertEqual(titles, ["Sobi restart 2026-12-11-1", "Sobi status status-1"])

    def test_no_or_invalid_restart_request_does_nothing(self):
        self.marker.write_text(TARGET + "\n")
        self.deployer.deploy()
        self.request_restart("not valid; rm -rf /")
        self.deployer.deploy()
        self.assertFalse(self.restart_calls())
        self.assertFalse((self.state / "restart-handled").exists())

    def test_no_marker_triggers_initial_deployment(self):
        self.marker.unlink()
        self.expected_marker = None
        self.deployer.deploy()
        self.assertTrue(any("up" in command for command in self.calls))
        self.assertEqual(self.marker.read_text().strip(), TARGET)

    def test_local_changes_are_refused_before_fetch(self):
        self.dirty = True
        with self.assertRaisesRegex(deploy.DeploymentError, "local changes"):
            self.deployer.deploy()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.marker.read_text().strip(), PREVIOUS)

    def test_wrong_branch_is_refused(self):
        self.branch = "development"
        with self.assertRaisesRegex(deploy.DeploymentError, "branch master"):
            self.deployer.deploy()
        self.assertFalse(any("fetch" in command for command in self.calls))

    def test_diverged_history_is_refused_even_when_marker_matches(self):
        self.marker.write_text(TARGET + "\n")
        self.failure = "merge-base"
        with self.assertRaises(deploy.DeploymentError):
            self.deployer.deploy()
        self.assertFalse(any("merge" in command for command in self.calls))

    def test_failure_keeps_marker_and_next_poll_retries(self):
        for stage in ("fetch", "merge", "build", "pg_dump", "pg_restore", "up", "inspect"):
            with self.subTest(stage=stage):
                self.failure = stage
                with self.assertRaises(deploy.DeploymentError):
                    self.deployer.deploy()
                self.assertEqual(self.marker.read_text().strip(), PREVIOUS)
                self.assertFalse(list((self.state / "backups").glob("*.partial")))
        self.failure = None
        self.deployer.deploy()
        self.assertEqual(self.marker.read_text().strip(), TARGET)

    def test_build_failure_does_not_back_up_or_restart(self):
        self.failure = "build"
        with self.assertRaises(deploy.DeploymentError):
            self.deployer.deploy()
        self.assertFalse(any("pg_dump" in command or "up" in command for command in self.calls))

    def test_build_timeout_kills_group_logs_output_and_retries(self):
        process = Mock(pid=12345, returncode=-9)
        process.communicate.side_effect = [
            subprocess.TimeoutExpired("docker compose build", 900),
            (b"partial build output\n", b"credential helper stalled\n"),
        ]

        def run(command, **kwargs):
            if "build" in command:
                self.calls.append(command)
                return deploy.Deployer.run(self.deployer, command, **kwargs)
            return self.run_command(command, **kwargs)

        self.deployer.run.side_effect = run
        with patch.object(deploy.subprocess, "Popen", return_value=process) as popen:
            with patch.object(deploy.os, "killpg") as killpg:
                with self.assertRaisesRegex(deploy.DeploymentError, "timed out after 900"):
                    self.deployer.deploy()
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        process.communicate.assert_any_call(timeout=900)
        killpg.assert_called_once_with(12345, deploy.signal.SIGKILL)
        self.assertEqual(process.communicate.call_count, 2)
        messages = [
            call.args[0] % call.args[1:] for call in self.logger.info.call_args_list
        ]
        self.assertIn("partial build output", messages)
        self.assertIn("credential helper stalled", messages)
        self.assertEqual(self.marker.read_text().strip(), PREVIOUS)
        self.assertFalse(any("pg_dump" in command or "up" in command for command in self.calls))
        self.deployer.run.side_effect = self.run_command
        self.deployer.deploy()
        self.assertEqual(self.marker.read_text().strip(), TARGET)

    def test_timeout_handles_process_group_already_exited(self):
        process = Mock(pid=12345, returncode=0)
        process.communicate.side_effect = [
            subprocess.TimeoutExpired("build", 1), (b"", b""),
        ]
        with patch.object(deploy.subprocess, "Popen", return_value=process):
            with patch.object(deploy.os, "killpg", side_effect=ProcessLookupError):
                with self.assertRaisesRegex(deploy.DeploymentError, "timed out"):
                    deploy.Deployer.run(self.deployer, ["docker", "compose"], timeout=1)

    def test_real_timeout_kills_child_holding_output_pipes_open(self):
        # Both processes would hold the pipes open for 10 seconds if only the
        # parent were killed. No Docker or production resources are involved.
        child = "import time; print('child ready', flush=True); time.sleep(10)"
        parent = (
            "import subprocess, sys, time; "
            f"subprocess.Popen([sys.executable, '-c', {child!r}]); "
            "time.sleep(10)"
        )
        started = time.monotonic()
        with self.assertRaisesRegex(deploy.DeploymentError, "timed out"):
            deploy.Deployer.run(
                self.deployer, [sys.executable, "-c", parent], timeout=1
            )
        self.assertLess(time.monotonic() - started, 5)
        messages = [call.args[1] for call in self.logger.info.call_args_list]
        self.assertIn("child ready", messages)

    def test_build_timeout_configuration(self):
        self.assertEqual(self.deployer.build_timeout, 900)
        args = deploy.parse_args(self.argv + ["--build-timeout", "1200"])
        self.assertEqual(deploy.Deployer(args, self.logger).build_timeout, 1200)
        for value in ("0", "-1", "invalid"):
            with self.subTest(value=value), patch("sys.stderr"):
                with self.assertRaises(SystemExit):
                    deploy.parse_args(self.argv + ["--build-timeout", value])

    def test_timed_command_success_and_failure(self):
        for code in (0, 1):
            process = Mock(returncode=code)
            process.communicate.return_value = (b"build output\n", b"build error\n")
            with self.subTest(code=code):
                with patch.object(deploy.subprocess, "Popen", return_value=process):
                    if code:
                        with self.assertRaisesRegex(deploy.DeploymentError, "exit 1"):
                            deploy.Deployer.run(
                                self.deployer, ["docker", "compose"], timeout=10
                            )
                    else:
                        self.assertEqual(
                            deploy.Deployer.run(
                                self.deployer, ["docker", "compose"], timeout=10
                            ),
                            "build output",
                        )

    def test_invalid_or_failed_backup_prevents_restart(self):
        for failure in ("pg_dump", "pg_restore"):
            with self.subTest(failure=failure):
                self.calls.clear()
                self.failure = failure
                with self.assertRaises(deploy.DeploymentError):
                    self.deployer.deploy()
                self.assertFalse(any("up" in command for command in self.calls))
        self.failure = None
        self.dump = b""
        with self.assertRaisesRegex(deploy.DeploymentError, "empty"):
            self.deployer.deploy()
        self.assertFalse(any("up" in command for command in self.calls))

    def test_unhealthy_container_cannot_advance_marker(self):
        self.health = "unhealthy"
        with self.assertRaisesRegex(deploy.DeploymentError, "healthy"):
            self.deployer.deploy()
        self.assertEqual(self.marker.read_text().strip(), PREVIOUS)

    def test_backups_are_preserved_across_retries(self):
        self.failure = "up"
        for _ in range(2):
            with self.assertRaises(deploy.DeploymentError):
                self.deployer.deploy()
        self.assertEqual(len(list((self.state / "backups").glob("*.dump"))), 2)

    def test_compose_overrides_and_backup_directory(self):
        args = deploy.parse_args(
            self.argv
            + [
                "--compose-file", "docker-compose.prod.yml",
                "--compose-file", "docker-compose.lan.yml",
                "--backup-dir", str(self.root / "external-backups"),
            ]
        )
        configured = deploy.Deployer(args, self.logger)
        self.assertEqual(configured.compose.count("-f"), 2)
        self.assertIn(str(self.repo / "docker-compose.lan.yml"), configured.compose)
        self.assertEqual(configured.backups, self.root / "external-backups")

    def test_state_cannot_be_reused_for_another_checkout(self):
        (self.state / "checkout").write_text("/another/checkout\n")
        with self.assertRaisesRegex(deploy.DeploymentError, "another checkout"):
            self.deployer.deploy()
        self.assertFalse(self.calls)

    def test_state_and_backups_cannot_live_inside_checkout(self):
        for option in ("--state-dir", "--backup-dir"):
            with self.subTest(option=option):
                args = deploy.parse_args(self.argv + [option, str(self.repo / "state")])
                with self.assertRaisesRegex(deploy.DeploymentError, "outside"):
                    deploy.Deployer(args, self.logger)

    def test_changes_during_build_prevent_backup_and_restart(self):
        def run(command, **kwargs):
            result = self.run_command(command, **kwargs)
            if "build" in command:
                self.dirty = True
            return result

        self.deployer.run.side_effect = run
        with self.assertRaisesRegex(deploy.DeploymentError, "local changes"):
            self.deployer.deploy()
        self.assertFalse(any("pg_dump" in command or "up" in command for command in self.calls))

    def test_os_lock_skips_overlapping_deployments_and_releases_on_exit(self):
        with (self.state / "deploy.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(deploy.Deployer, "deploy") as run:
                self.assertEqual(deploy.main(self.argv), 0)
                run.assert_not_called()
        with patch.object(deploy.Deployer, "deploy") as run:
            self.assertEqual(deploy.main(self.argv), 0)
            run.assert_called_once()

    def test_failure_is_logged_and_returns_nonzero(self):
        with patch.object(
            deploy.Deployer, "deploy", side_effect=deploy.DeploymentError("build failed")
        ):
            self.assertEqual(deploy.main(self.argv), 1)
        log = (self.state / "deploy.log").read_text()
        self.assertIn("Deployment failed: build failed", log)
        self.assertIn("marker unchanged", log)
        self.assertEqual(self.marker.read_text().strip(), PREVIOUS)
        with patch.object(deploy.Deployer, "deploy") as run:
            self.assertEqual(deploy.main(self.argv), 0)
            run.assert_called_once()

    def test_main_keeps_process_umask_and_state_stays_private(self):
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        with patch.object(deploy.Deployer, "deploy"):
            self.assertEqual(deploy.main(self.argv), 0)
        current = os.umask(0o022)
        self.assertEqual(current, 0o022)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state / "deploy.log").stat().st_mode), 0o600)

    def test_backups_are_private(self):
        self.deployer.deploy()
        backups = self.state / "backups"
        self.assertEqual(stat.S_IMODE(backups.stat().st_mode), 0o700)
        for dump in backups.glob("*.dump"):
            self.assertEqual(stat.S_IMODE(dump.stat().st_mode), 0o600)

    def test_command_failure_logs_output(self):
        with patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["docker", "compose"], 1, b"build output\n", b"build error\n"
            )
            with self.assertRaises(deploy.DeploymentError):
                deploy.Deployer.run(self.deployer, ["docker", "compose", "build"])
        messages = [call.args[1] for call in self.logger.info.call_args_list]
        self.assertIn("build output", messages)
        self.assertIn("build error", messages)

    def test_real_git_refuses_untracked_and_staged_files_but_allows_ignored_env(self):
        subprocess.run(
            ["git", "init", "--quiet", "--initial-branch=master", str(self.repo)], check=True
        )
        (self.repo / ".git/info/exclude").write_text(".env.production\n")
        (self.repo / ".env.production").write_text("TEST_VALUE=not-a-secret\n")
        self.runner.stop()
        # This exercises Git for real, but never contacts a remote or runs Docker.
        self.deployer.require_clean_checkout()
        file = self.repo / "local.txt"
        file.write_text("local work\n")
        with self.assertRaisesRegex(deploy.DeploymentError, "local changes"):
            self.deployer.require_clean_checkout()
        subprocess.run(["git", "-C", str(self.repo), "add", "local.txt"], check=True)
        with self.assertRaisesRegex(deploy.DeploymentError, "local changes"):
            self.deployer.require_clean_checkout()

    def test_documented_launchd_schedule_is_valid(self):
        documentation = (Path(__file__).resolve().parents[2] / "SELF-HOSTING.md").read_text()
        xml = documentation.split("```xml\n", 1)[1].split("\n```", 1)[0]
        agent = plistlib.loads(xml.encode())
        self.assertEqual(agent["StartInterval"], 60)
        self.assertTrue(agent["RunAtLoad"])
        self.assertIn("--repo", agent["ProgramArguments"])
        self.assertIn("--state-dir", agent["ProgramArguments"])
        self.assertIn("Docker.app", agent["EnvironmentVariables"]["PATH"])
        self.assertEqual(
            agent["EnvironmentVariables"]["DOCKER_CONFIG"],
            "/Users/YOU/.config/sobi-deploy-docker",
        )
        self.assertEqual(
            agent["EnvironmentVariables"]["DOCKER_HOST"],
            "unix:///Users/YOU/.docker/run/docker.sock",
        )


if __name__ == "__main__":
    unittest.main()
