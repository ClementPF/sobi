#!/usr/bin/env python3
"""Poll a trusted Git branch and deploy an already provisioned Compose stack."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
from http.client import HTTPException
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


# Changing this file's token on the deployed branch makes the poller recreate the stack once.
RESTART_REQUEST = Path("scripts/restart-request")
# Changing this file's token sends one status report through ntfy; nothing is restarted.
STATUS_REQUEST = Path("scripts/status-request")
RESTART_SERVICES = ("db", "api", "web")
# Already pulled for the db service, so probing Docker's disk needs no download.
DISK_PROBE_IMAGE = "postgres:17-alpine"
DOCKER_DESKTOP_DATA = Path("Library/Containers/com.docker.docker/Data/vms/0/data")
DU_TIMEOUT = 180
DOCKER_INFO = ["docker", "info", "--format", "{{.ServerVersion}}"]
DOCKER_START_TIMEOUT = 240
# Postgres refuses to start when postmaster.pid's first line is not a PID ("bogus data in
# lock file"); a crash on a full disk leaves it zero-filled. A file with a real PID is left for
# Postgres, which checks itself whether that process is still alive.
CLEAR_STALE_PG_LOCK = (
    'lock="$PGDATA/postmaster.pid"; '
    'if [ ! -f "$lock" ]; then echo "No postmaster.pid"; exit 0; fi; '
    'echo "postmaster.pid is $(wc -c < "$lock") bytes, starting:"; '
    'head -c 32 "$lock" | od -c | head -n 2; '
    'pid=$(head -n 1 "$lock" | tr -d "\\000"); '
    'case "$pid" in '
    '""|*[!0-9]*) rm "$lock" && echo "Removed postmaster.pid without a valid PID" ;; '
    '*) echo "Kept postmaster.pid with PID $pid" ;; '
    'esac'
)
MIN_REPORTED_KB = 100 * 1024
# The usual space hogs on a Mac, measured one by one: a single scan of the home folder
# takes longer than a poll can wait.
SPACE_SUSPECTS = (
    ".Trash", "Downloads", "Desktop", "Documents", "Movies", "Pictures", "Music",
    ".npm", ".cache", "Library/Caches", "Library/Developer", "Library/Application Support",
    "Library/Containers", "Library/Group Containers", "Library/Mobile Documents",
    "Library/Messages", "Library/Mail", "Library/Logs",
)
# Every APFS volume shares the disk: swap (VM) and system volumes count against free space.
APFS_VOLUMES = ("/", "/System/Volumes/Data", "/System/Volumes/VM", "/System/Volumes/Preboot")
# ntfy turns longer messages into attachments.
NTFY_BODY_LIMIT = 3800


def fit_tail(text, limit):
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


class DeploymentError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        # Never forward a publishing credential to a redirect destination.
        return None


class NtfyNotifier:
    def __init__(self, url, token, logger):
        self.url = url
        self.token = token
        self.logger = logger

    @classmethod
    def from_env(cls, logger, environment=None):
        environment = os.environ if environment is None else environment
        url = (
            environment.get("NTFY_URL") or environment.get("NTFY_TOPIC_URL") or ""
        ).strip()
        topic = environment.get("NTFY_TOPIC", "").strip()
        if not url and topic:
            server = (
                environment.get("NTFY_SERVER")
                or environment.get("NTFY_BASE_URL")
                or "https://ntfy.sh"
            ).strip()
            url = (
                topic if topic.startswith(("https://", "http://"))
                else f"{server.rstrip('/')}/{topic}"
            )
        if not url:
            return None
        token = environment.get("NTFY_TOKEN", "").strip()
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ("https", "http")
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or not re.fullmatch(
                    r"[-_A-Za-z0-9]{1,64}", parsed.path.rstrip("/").rsplit("/", 1)[-1]
                )
                or any(ord(char) < 32 for char in url + token)
            ):
                raise ValueError("Invalid ntfy configuration")
            # Validate a malformed port here, not after a deployment has finished.
            parsed.port
        except ValueError:
            logger.warning(
                "Invalid ntfy configuration; notifications disabled. "
                "Check NTFY_URL/NTFY_TOPIC and NTFY_TOKEN."
            )
            return None
        return cls(url.rstrip("/"), token, logger)

    def send(self, notification):
        components = notification["components"]
        labels = {"web": "Frontend", "api": "Backend"}
        names = [
            label.lower() for service, label in labels.items() if service in components
        ]
        lines = [f"Sobi deployment {notification['commit'][:12]} is healthy."]
        for service, label in labels.items():
            if service in components:
                version = components[service].removeprefix("sha256:")[:12]
                lines.append(f"{label}: {version}")
        return self.send_message(f"Sobi updated: {' and '.join(names)}", "\n".join(lines))

    def send_message(self, title, body):
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": title,
            "Tags": "sobi,deploy",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(
            self.url, data=body.encode("utf-8"), headers=headers, method="POST",
        )
        try:
            with build_opener(NoRedirect()).open(request, timeout=5) as response:
                if not 200 <= response.status < 300:
                    raise OSError("ntfy did not accept the notification")
        except (OSError, ValueError, HTTPException) as error:
            if isinstance(error, HTTPError):
                error.close()
            # URLs, tokens, and response bodies can contain secrets.
            self.logger.warning(
                "ntfy delivery failed (%s); will retry on the next poll.",
                type(error).__name__,
            )
            return False
        self.logger.info("ntfy notification delivered")
        return True


class Deployer:
    def __init__(self, args, logger):
        self.repo = args.repo.resolve()
        self.state = args.state_dir.resolve()
        self.backups = (args.backup_dir or self.state / "backups").resolve()
        if self.state.is_relative_to(self.repo) or self.backups.is_relative_to(self.repo):
            raise DeploymentError("State and backup directories must be outside the checkout.")
        self.branch = args.branch
        self.health_timeout = args.health_timeout
        self.build_timeout = args.build_timeout
        self.logger = logger
        self.notifier = NtfyNotifier.from_env(logger)
        self.compose = ["docker", "compose", "--project-directory", str(self.repo)]
        for file in args.compose_file or ["docker-compose.prod.yml"]:
            self.compose.extend(["-f", str(self.repo / file)])
        self.compose.extend(["--env-file", str(self.repo / args.env_file)])

    def run(
        self, command, *, capture=False, stdout=None, stdin=None, timeout=None, check=True
    ):
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=15")
        options = dict(
            cwd=self.repo,
            env=env,
            stdin=stdin,
            stdout=stdout if stdout is not None else subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        timed_out = False
        if timeout is None:
            result = subprocess.run(command, **options)
        else:
            # Compose can spawn buildx and credential helpers. Isolate the build
            # so a timeout kills those children too, not just the Compose CLI.
            process = subprocess.Popen(command, start_new_session=True, **options)
            try:
                output, errors = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                output, errors = process.communicate()
            result = subprocess.CompletedProcess(
                command, process.returncode, output, errors
            )
        output = (result.stdout or b"").decode("utf-8", errors="replace")
        errors = result.stderr.decode("utf-8", errors="replace")
        if not capture or result.returncode or timed_out:
            for line in (output + errors).splitlines():
                self.logger.info("%s", line)
        if timed_out:
            raise DeploymentError(
                f"{command[0]} {command[1]} timed out after {timeout} seconds; "
                "build process group killed"
            )
        if result.returncode and check:
            error = DeploymentError(
                f"{command[0]} {command[1]} failed (exit {result.returncode})"
            )
            error.details = (output + errors).strip()[-300:]
            raise error
        return output.strip()

    def git(self, *args):
        return self.run(["git", *args], capture=True)

    def require_clean_checkout(self):
        if self.git("status", "--porcelain", "--untracked-files=all"):
            raise DeploymentError(
                "Checkout has local changes or untracked files; refusing to deploy."
            )
        if self.git("symbolic-ref", "--short", "HEAD") != self.branch:
            raise DeploymentError(f"Checkout must be on branch {self.branch}.")

    def backup(self, target):
        self.backups.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.backups.chmod(0o700)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        fd, temporary = tempfile.mkstemp(
            prefix=f"{timestamp}-{target[:12]}-", suffix=".partial", dir=self.backups
        )
        temporary = Path(temporary)
        try:
            self.logger.info("Backing up Postgres before restarting the API")
            with os.fdopen(fd, "wb") as dump:
                self.run(
                    self.compose
                    + ["exec", "-T", "db", "pg_dump", "-U", "sobi", "-Fc", "sobi"],
                    stdout=dump,
                )
                dump.flush()
                os.fsync(dump.fileno())
            if temporary.stat().st_size == 0:
                raise DeploymentError("Database backup is empty.")
            with temporary.open("rb") as dump:
                self.run(
                    self.compose + ["exec", "-T", "db", "pg_restore", "--list"],
                    stdin=dump,
                    capture=True,
                )
            destination = temporary.with_suffix(".dump")
            os.replace(temporary, destination)
            self.logger.info("Database backup verified: %s", destination)
        finally:
            temporary.unlink(missing_ok=True)

    def record_success(self, target):
        self.write_text(self.state / "deployed-commit", target + "\n")

    def write_text(self, path, text):
        fd, temporary = tempfile.mkstemp(prefix=path.name + "-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as output:
                output.write(text)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def write_json(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=path.name + "-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as output:
                json.dump(value, output)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def image_versions(self):
        versions = {}
        for service in ("api", "web"):
            container = self.run(
                self.compose + ["ps", "--all", "--quiet", service], capture=True
            )
            if not container or len(container.splitlines()) != 1:
                raise DeploymentError(f"Expected exactly one {service} container.")
            image = self.run(
                ["docker", "inspect", "--format", "{{.Image}}", container], capture=True
            )
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise DeploymentError(f"Could not determine {service} image version.")
            versions[service] = image
        return versions

    def notification_baseline(self):
        if not self.notifier:
            return None
        path = self.state / "deployed-images.json"
        try:
            if path.exists():
                versions = json.loads(path.read_text())
                if not isinstance(versions, dict) or any(
                    not isinstance(versions.get(service), str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", versions[service])
                    for service in ("api", "web")
                ):
                    raise ValueError("Invalid image version state")
                return versions
            versions = self.image_versions()
            # Keep the last good baseline even if an attempted deployment partially restarts.
            self.write_json(path, versions)
            return versions
        except (DeploymentError, OSError, ValueError):
            self.logger.warning(
                "Could not establish ntfy image-version baseline; deployment will continue."
            )
            return None

    def flush_notifications(self):
        if not self.notifier:
            return
        for path in sorted((self.state / "notifications").glob("*.json")):
            try:
                notification = json.loads(path.read_text())
                components = notification.get("components")
                if (
                    not isinstance(notification.get("commit"), str)
                    or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", notification["commit"])
                    or not isinstance(components, dict)
                    or not components
                    or any(
                        service not in ("api", "web")
                        or not isinstance(version, str)
                        or not re.fullmatch(r"sha256:[0-9a-f]{64}", version)
                        for service, version in components.items()
                    )
                ):
                    raise ValueError("Invalid pending notification")
                if not self.notifier.send(notification):
                    break
                path.unlink()
            except (OSError, ValueError, AttributeError):
                self.logger.warning(
                    "Could not process an ntfy queue entry; deployment will continue."
                )

    def notify_deployment(self, target, previous):
        if not self.notifier or previous is None:
            return
        try:
            current = self.image_versions()
            changed = {
                service: version for service, version in current.items()
                if previous.get(service) != version
            }
            if changed:
                self.write_json(
                    self.state / "notifications" / f"{target}.json",
                    {"commit": target, "components": changed},
                )
            self.write_json(self.state / "deployed-images.json", current)
            self.flush_notifications()
        except (DeploymentError, OSError, ValueError):
            self.logger.warning(
                "Could not queue ntfy deployment notification; "
                "successful deployment is unchanged."
            )

    def claim_request(self, request, handled_name):
        """Return a request's token the first time it is seen, recording it as handled."""
        request = self.repo / request
        if not request.exists():
            return None
        token = request.read_text().strip()
        handled = self.state / handled_name
        if handled.exists() and handled.read_text().strip() == token:
            return None
        if not re.fullmatch(r"[-_.:A-Za-z0-9]{1,64}", token):
            self.logger.warning("Ignoring invalid request in %s", request.name)
            return None
        # Record first: a failing request must not repeat on every poll.
        self.write_text(handled, token + "\n")
        return token

    def handle_status_request(self):
        token = self.claim_request(STATUS_REQUEST, "status-handled")
        if token is None:
            return
        report = self.status_report()
        self.logger.info("Status request %s:\n%s", token, report)
        if self.notifier:
            self.notifier.send_message(f"Sobi status {token}", report)

    def status_report(self):
        containers = self.try_run(
            self.compose
            + ["ps", "--all", "--format", "{{.Service}}: {{.Status}}", *RESTART_SERVICES]
        )
        lan_ip = next(
            (
                address for address in (
                    self.try_run(["ipconfig", "getifaddr", interface])
                    for interface in ("en0", "en1")
                )
                if re.fullmatch(r"[0-9.]+", address)
            ),
            "unknown",
        )
        ssh = "open" if self.port_open("127.0.0.1", 22) else "closed"
        return "\n\n".join([
            "Containers:\n" + containers,
            "Disk:\n" + self.try_run(["df", "-h", str(self.repo)]),
            f"LAN IP: {lan_ip}",
            # Remote Login (macOS SSH) listens on port 22; closed means it is turned off.
            f"SSH (Remote Login) port 22: {ssh}",
        ])

    def port_open(self, host, port):
        try:
            self.run(["nc", "-z", "-G", "3", host, str(port)], capture=True)
        except (DeploymentError, OSError):
            return False
        return True

    def handle_restart_request(self):
        token = self.claim_request(RESTART_REQUEST, "restart-handled")
        if token is None:
            return
        services = list(RESTART_SERVICES)
        self.logger.info("Restart request %s: recreating %s", token, ", ".join(services))
        # Keep the state before the restart in deploy.log for diagnosis.
        self.try_run(self.compose + ["ps", "--all"])
        self.try_run(self.compose + ["logs", "--no-color", "--tail", "200", *services])
        self.ensure_docker_running()
        self.free_docker_space()
        lock_cleanup = self.clear_stale_postgres_lock()
        try:
            self.run(
                self.compose
                + [
                    "up", "-d", "--no-build", "--force-recreate", "--wait",
                    "--wait-timeout", str(self.health_timeout), *services,
                ]
            )
        except DeploymentError as error:
            self.logger.error("Restart request %s failed: %s", token, error)
            report = self.restart_diagnostics(services, lock_cleanup)
            self.logger.error("Restart diagnostics:\n%s", report)
            if self.notifier:
                self.notifier.send_message(f"Sobi restart {token} failed", report)
            return
        self.logger.info("Restart request %s: all services are healthy", token)
        if self.notifier:
            self.notifier.send_message(
                f"Sobi restart {token}",
                f"Recreated {', '.join(services)}: all services are healthy.",
            )

    def try_run(self, command, check=True):
        try:
            return self.run(command, capture=True, check=check)
        except (DeploymentError, OSError) as error:
            details = getattr(error, "details", "")
            return f"({error})" + (f"\n{details}" if details else "")

    def ensure_docker_running(self):
        if not self.try_run(DOCKER_INFO).startswith("("):
            return
        self.logger.info("Docker daemon unreachable; starting Docker Desktop")
        self.logger.info("%s", self.try_run(["open", "-g", "-a", "Docker"]))
        deadline = time.monotonic() + DOCKER_START_TIMEOUT
        while time.monotonic() < deadline:
            time.sleep(5)
            if not self.try_run(DOCKER_INFO).startswith("("):
                self.logger.info("Docker Desktop is running")
                return
        self.logger.error(
            "Docker Desktop did not start within %s seconds", DOCKER_START_TIMEOUT
        )

    def folder_sizes(self, paths):
        def measure(path):
            # du exits nonzero on folders macOS privacy settings hide; the total still counts.
            try:
                output = self.run(
                    ["du", "-sk", str(path)], capture=True, check=False, timeout=DU_TIMEOUT
                )
            except (DeploymentError, OSError):
                return path, None
            size = output.partition("\t")[0]
            return path, int(size) if size.isdigit() else None

        with ThreadPoolExecutor(max_workers=6) as pool:
            sizes = list(pool.map(measure, [path for path in paths if path.exists()]))
        home = Path.home()
        # Folders too big to measure in time come first: they are the likeliest culprits.
        sizes = sorted(
            (entry for entry in sizes if entry[1] is None or entry[1] >= MIN_REPORTED_KB),
            key=lambda entry: (entry[1] is not None, -(entry[1] or 0)),
        )
        return "\n".join(
            ("  >" + str(DU_TIMEOUT) + "s" if size is None else f"{size / 1024 ** 2:6.1f}G")
            + " " + ("~/" + str(path.relative_to(home)) if path.is_relative_to(home) else str(path))
            for path, size in sizes
        ) or "(none found)"

    def local_snapshots(self):
        output = self.try_run(["tmutil", "listlocalsnapshots", "/"])
        if output.startswith("("):
            return output
        return f"{sum('com.apple' in line for line in output.splitlines())} local snapshots"

    def clear_stale_postgres_lock(self):
        # db must be stopped first, so no live server can own the lock file.
        stopped = self.try_run(self.compose + ["stop", "db"])
        cleared = self.try_run(
            self.compose
            + ["run", "--rm", "--no-deps", "-T", "--entrypoint", "sh", "db", "-c",
               CLEAR_STALE_PG_LOCK]
        )
        output = "\n".join(line for line in (stopped, cleared) if line)
        self.logger.info("Postgres lock cleanup:\n%s", output)
        return output

    def free_docker_space(self):
        # Only rebuildable data: dangling images left by earlier deploys and the build
        # cache. Tagged images, containers and volumes (the database) are kept.
        self.logger.info("Freeing Docker disk space before the restart")
        for command in (
            ["docker", "image", "prune", "--force"],
            ["docker", "builder", "prune", "--force"],
        ):
            self.logger.info("%s", self.try_run(command))

    def restart_diagnostics(self, services, lock_cleanup):
        statuses = self.try_run(
            self.compose
            + ["ps", "--all", "--format", "{{.Service}}: {{.Status}}", *services]
        )
        failing = [
            service for service in services
            if not re.search(rf"^{service}: Up .*\(healthy\)", statuses, re.MULTILINE)
        ]
        home = Path.home()
        sections = [
            "Containers:\n" + statuses,
            "Postgres lock cleanup:\n" + (lock_cleanup or "(no output)"),
            "APFS volumes (one shared disk):\n"
            + self.try_run(["df", "-h", *APFS_VOLUMES], check=False),
            "Swap: " + self.try_run(["sysctl", "-n", "vm.swapusage"]),
            "Time Machine: " + self.local_snapshots(),
            "Folder sizes:\n" + self.folder_sizes(
                [home / DOCKER_DESKTOP_DATA, self.backups]
                + [home / folder for folder in SPACE_SUSPECTS]
            ),
        ]
        docker = self.try_run(DOCKER_INFO)
        if docker.startswith("("):
            # Without a daemon every other Docker probe fails the same way.
            sections.append("Docker daemon:\n" + docker)
            return fit_tail("\n\n".join(sections), NTFY_BODY_LIMIT)
        sections += [
            # A container's root filesystem shows how full Docker's own disk is.
            "Docker disk:\n" + self.try_run([
                "docker", "run", "--rm", "--pull", "never", "--entrypoint", "df",
                DISK_PROBE_IMAGE, "-h", "/",
            ]),
            "Docker usage:\n" + self.try_run(["docker", "system", "df"]),
        ]
        summary = "\n\n".join(sections)
        logs = {
            service: self.try_run(
                self.compose + ["logs", "--no-color", "--tail", "40", service]
            )
            for service in failing
        }
        if not logs:
            return fit_tail(summary, NTFY_BODY_LIMIT)
        summary = summary[: NTFY_BODY_LIMIT // 2]
        budget = (NTFY_BODY_LIMIT - len(summary)) // len(logs) - 20
        return summary + "".join(
            f"\n\n{service} logs:\n{fit_tail(text, budget)}" for service, text in logs.items()
        )

    def deploy(self):
        # State must not accidentally suppress deployments for another checkout.
        binding = self.state / "checkout"
        if binding.exists() and binding.read_text().strip() != str(self.repo):
            raise DeploymentError("State directory belongs to another checkout.")
        binding.write_text(str(self.repo) + "\n")
        self.require_clean_checkout()
        self.logger.info("Fetching origin/%s", self.branch)
        self.git("check-ref-format", f"refs/heads/{self.branch}")
        self.git("fetch", "--no-tags", "origin", f"refs/heads/{self.branch}")
        target = self.git("rev-parse", "--verify", "FETCH_HEAD^{commit}")
        # Do this even if the marker matches: never accept local-only commits.
        try:
            self.git("merge-base", "--is-ancestor", "HEAD", target)
        except DeploymentError as error:
            raise DeploymentError(
                f"Checkout cannot fast-forward to origin/{self.branch}; refusing local-only history."
            ) from error
        marker = self.state / "deployed-commit"
        self.flush_notifications()
        # Before the already-deployed exit: the poll that fast-forwards to a new request
        # still runs the previous deploy.py, so the request is acted on by a later poll.
        self.handle_restart_request()
        self.handle_status_request()
        if marker.exists() and marker.read_text().strip() == target:
            self.logger.info("Already deployed %s; nothing to do", target)
            return
        previous_images = self.notification_baseline()
        # Check again after the fetch, before touching the working tree.
        self.require_clean_checkout()
        self.logger.info("Fast-forwarding checkout to %s", target)
        self.git("merge", "--ff-only", target)
        self.logger.info("Building API and web images (running containers stay up)")
        self.run(self.compose + ["build", "api", "web"], timeout=self.build_timeout)
        self.require_clean_checkout()
        if self.git("rev-parse", "HEAD") != target:
            raise DeploymentError("Checkout HEAD changed during the build; refusing to deploy.")
        self.backup(target)
        self.logger.info("Deploying API and web; waiting for health checks")
        self.run(
            self.compose
            + [
                "up", "-d", "--no-deps", "--no-build", "--wait",
                "--wait-timeout", str(self.health_timeout), "api", "web",
            ]
        )
        # --wait accepts 'running' for services without a healthcheck. Require
        # explicit healthy status for both services before advancing the marker.
        for service in ("api", "web"):
            container = self.run(
                self.compose + ["ps", "--all", "--quiet", service], capture=True
            )
            if not container or len(container.splitlines()) != 1:
                raise DeploymentError(f"Expected exactly one {service} container.")
            health = self.run(
                ["docker", "inspect", "--format", "{{.State.Health.Status}}", container],
                capture=True,
            )
            if health != "healthy":
                raise DeploymentError(f"{service} did not report healthy.")
        self.record_success(target)
        self.logger.info("Successfully deployed %s", target)
        self.notify_deployment(target, previous_images)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--branch", default="master")
    parser.add_argument("--compose-file", action="append")
    parser.add_argument("--env-file", default=".env.production")
    parser.add_argument("--health-timeout", type=int, default=180)
    parser.add_argument("--build-timeout", type=int, default=900)
    args = parser.parse_args(argv)
    if args.health_timeout <= 0:
        parser.error("--health-timeout must be positive")
    if args.build_timeout <= 0:
        parser.error("--build-timeout must be positive")
    return args


def main(argv=None):
    args = parse_args(argv)
    # Keep the process umask: Git and Docker builds inherit it, and an owner-only umask
    # makes checked-out files unreadable to nginx inside the web image.
    state = args.state_dir.resolve()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    # flock is available on macOS/Linux through Python even without a flock CLI.
    # The OS releases the lock on exit/crash; never unlink the shared lock file.
    with (state / "deploy.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another deployment is running; skipping this poll.", file=sys.stderr)
            return 0
        logger = logging.getLogger("sobi.deploy")
        logger.setLevel(logging.INFO)
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        log_file = state / "deploy.log"
        handlers = [
            RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3),
            logging.StreamHandler(),
        ]
        log_file.chmod(0o600)
        for handler in handlers:
            handler.setFormatter(formatter)
            logger.addHandler(handler)
        try:
            Deployer(args, logger).deploy()
            return 0
        except (DeploymentError, OSError, subprocess.SubprocessError) as error:
            logger.error("Deployment failed: %s. Successful-commit marker unchanged.", error)
            return 1
        finally:
            for handler in handlers:
                logger.removeHandler(handler)
                handler.close()


if __name__ == "__main__":
    sys.exit(main())
