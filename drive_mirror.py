#!/usr/bin/env python3
"""Trigger an existing two-way sync after local or Drive-side changes."""

from __future__ import annotations

import configparser
import fnmatch
import json
import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer


LOG = logging.getLogger("drive_mirror")
DRIVE_API = "https://www.googleapis.com/drive/v3"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
REMOTE_NAME = "gdrive_ko"
WRAPPER_SKIPPED = 75
EXCLUDED_NAMES = (".nextcloudsync.log", ".owncloudsync.log")
# Drive changes Google timestamps within this margin of a sync's own run are
# taken to be that sync's writes (allows for clock skew between T16 and Google).
SYNC_ECHO_MARGIN = timedelta(seconds=5)


class DriveApiError(Exception):
    def __init__(self, status: int, message: str = "Drive API request failed"):
        super().__init__(message)
        self.status = status


class PageTokenExpired(DriveApiError):
    pass


@dataclass(frozen=True)
class Settings:
    root: Path
    wrapper: Path
    state_dir: Path
    config: Path
    poll_seconds: float = 5.0
    debounce_seconds: float = 15.0

    @classmethod
    def from_env(cls) -> Settings:
        home = Path.home()
        return cls(
            root=Path(os.environ.get("DRIVE_MIRROR_ROOT", home / "Nextcloud")),
            wrapper=Path(
                os.environ.get(
                    "DRIVE_MIRROR_WRAPPER",
                    home / ".local/bin/nextcloud-drive-sync",
                )
            ),
            state_dir=Path(
                os.environ.get(
                    "DRIVE_MIRROR_STATE",
                    home / ".local/state/drive-nextcloud-mirror",
                )
            ),
            config=Path(
                os.environ.get(
                    "DRIVE_MIRROR_CONFIG",
                    os.environ.get(
                        "RCLONE_CONFIG", home / ".config/rclone/rclone.conf"
                    ),
                )
            ),
            poll_seconds=float(os.environ.get("DRIVE_MIRROR_POLL_SECONDS", "5")),
            debounce_seconds=float(
                os.environ.get("DRIVE_MIRROR_DEBOUNCE_SECONDS", "15")
            ),
        )


@dataclass
class OAuthCredentials:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    access_token: str = field(repr=False)
    expiry: datetime

    @classmethod
    def from_rclone_config(
        cls, config_path: Path, remote: str = REMOTE_NAME
    ) -> OAuthCredentials:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with config_path.open(encoding="utf-8") as config_file:
                parser.read_file(config_file)
        except OSError as exc:
            raise RuntimeError("Could not read the rclone configuration") from exc

        if not parser.has_section(remote):
            raise RuntimeError("The configured rclone remote was not found")
        section = parser[remote]
        try:
            token = json.loads(section["token"])
            expiry = datetime.fromisoformat(
                token["expiry"].replace("Z", "+00:00")
            )
            credentials = cls(
                client_id=section["client_id"],
                client_secret=section["client_secret"],
                refresh_token=token["refresh_token"],
                access_token=token["access_token"],
                expiry=expiry,
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                "The configured rclone remote has incomplete OAuth credentials"
            ) from exc

        if expiry.tzinfo is None:
            credentials.expiry = expiry.replace(tzinfo=timezone.utc)
        return credentials

    def refresh(self, opener: Callable = urlopen) -> None:
        body = urlencode(
            {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
                "grant_type": "refresh_token",
            }
        ).encode()
        request = Request(
            OAUTH_TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with opener(request, timeout=30) as response:
                result = json.loads(response.read())
        except HTTPError as exc:
            raise DriveApiError(exc.code, "OAuth token refresh failed") from None
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("OAuth token refresh failed") from exc

        try:
            self.access_token = result["access_token"]
            self.expiry = datetime.now(timezone.utc) + timedelta(
                seconds=int(result["expires_in"])
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("OAuth token response was incomplete") from exc
        if result.get("refresh_token"):
            self.refresh_token = result["refresh_token"]

    def valid_access_token(self, opener: Callable = urlopen) -> str:
        if self.expiry <= datetime.now(timezone.utc) + timedelta(seconds=60):
            self.refresh(opener)
        return self.access_token


class DriveApi:
    def __init__(
        self,
        credentials: OAuthCredentials,
        opener: Callable = urlopen,
    ):
        self.credentials = credentials
        self.opener = opener

    def _get_json(self, path: str, params: dict[str, str]) -> dict:
        url = f"{DRIVE_API}/{path}?{urlencode(params)}"
        for attempt in range(2):
            request = Request(
                url,
                headers={
                    "Authorization": (
                        f"Bearer {self.credentials.valid_access_token(self.opener)}"
                    )
                },
            )
            try:
                with self.opener(request, timeout=30) as response:
                    return json.loads(response.read())
            except HTTPError as exc:
                if exc.code == 401 and attempt == 0:
                    self.credentials.refresh(self.opener)
                    continue
                if exc.code == 410:
                    raise PageTokenExpired(410, "Drive page token expired") from None
                raise DriveApiError(exc.code) from None
            except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                raise RuntimeError("Drive API request failed") from exc
        raise DriveApiError(401)

    def get_start_page_token(self) -> str:
        response = self._get_json(
            "changes/startPageToken", {"fields": "startPageToken"}
        )
        token = response.get("startPageToken")
        if not isinstance(token, str) or not token:
            raise RuntimeError("Drive did not return a start page token")
        return token

    def changes_since(
        self,
        page_token: str,
        ignore_between: tuple[datetime, datetime] | None = None,
    ) -> tuple[str, bool]:
        """Return the next page token and whether Drive changed.

        Changes whose Drive timestamp falls inside ``ignore_between`` (the
        last sync's run, widened by SYNC_ECHO_MARGIN) don't count: Drive's
        change feed can list a sync's own writes only after the sync has
        finished, which would otherwise start a second, empty sync.
        """
        changed = False
        ignored = 0
        current_token = page_token
        while True:
            response = self._get_json(
                "changes",
                {
                    "pageToken": current_token,
                    "pageSize": "1000",
                    "includeRemoved": "true",
                    "restrictToMyDrive": "true",
                    "fields": "changes(fileId,time),nextPageToken,newStartPageToken",
                },
            )
            changes = response.get("changes", [])
            if not isinstance(changes, list):
                raise RuntimeError("Drive returned an invalid changes list")
            for change in changes:
                if is_sync_echo(change, ignore_between):
                    ignored += 1
                else:
                    changed = True

            next_page_token = response.get("nextPageToken")
            if next_page_token:
                current_token = next_page_token
                continue

            new_start_token = response.get("newStartPageToken")
            if not isinstance(new_start_token, str) or not new_start_token:
                raise RuntimeError("Drive did not return a new start page token")
            if ignored:
                LOG.info("Ignored %d Drive changes made by the last sync", ignored)
            return new_start_token, changed


def is_sync_echo(
    change: object, window: tuple[datetime, datetime] | None
) -> bool:
    """True if Drive timestamps the change inside the last sync's run."""
    if window is None or not isinstance(change, dict):
        return False
    stamp = change.get("time")
    if not isinstance(stamp, str):
        return False
    try:
        changed_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if changed_at.tzinfo is None:
        changed_at = changed_at.replace(tzinfo=timezone.utc)
    started, finished = window
    return started - SYNC_ECHO_MARGIN <= changed_at <= finished + SYNC_ECHO_MARGIN


class PageTokenStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> str | None:
        try:
            value = self.path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        if not value:
            raise RuntimeError("The saved Drive page token is empty")
        return value

    def save(self, token: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent)
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as token_file:
                token_file.write(token + "\n")
                token_file.flush()
                os.fsync(token_file.fileno())
            os.replace(tmp_path, self.path)
        finally:
            tmp_path.unlink(missing_ok=True)


def is_excluded_path(path: str) -> bool:
    name = Path(path).name
    return (
        fnmatch.fnmatchcase(name, ".sync_*.db*")
        or name in EXCLUDED_NAMES
    )


class LocalChangeTracker(FileSystemEventHandler):
    def __init__(self):
        self._lock = threading.Lock()
        self._last_change: float | None = None

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.event_type not in {"created", "deleted", "modified", "moved"}:
            return
        if event.is_directory and event.event_type == "modified":
            return
        paths = [getattr(event, "src_path", "")]
        destination = getattr(event, "dest_path", "")
        if destination:
            paths.append(destination)
        if any(path and is_excluded_path(path) for path in paths):
            return
        with self._lock:
            self._last_change = time.monotonic()

    def last_change(self) -> float | None:
        with self._lock:
            return self._last_change

    def clear(self) -> None:
        with self._lock:
            self._last_change = None


def run_wrapper(wrapper: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="drive-mirror-") as tmp_dir:
        result_file = Path(tmp_dir) / "result"
        environment = os.environ.copy()
        environment["DRIVE_SYNC_RESULT_FILE"] = str(result_file)
        try:
            result = subprocess.run(
                [str(wrapper)], check=False, env=environment
            ).returncode
        except OSError:
            LOG.exception("Could not start the sync wrapper")
            return 1
        if result == 0 and result_file.exists():
            if result_file.read_text(encoding="utf-8").strip() == "skipped":
                return WRAPPER_SKIPPED
        return result


def run_loop(
    settings: Settings,
    api: DriveApi,
    token_store: PageTokenStore,
    tracker: LocalChangeTracker,
    stop: threading.Event,
    sync_wrapper: Callable[[Path], int] = run_wrapper,
) -> None:
    page_token = token_store.load()
    if page_token is None:
        page_token = api.get_start_page_token()
        token_store.save(page_token)

    next_poll = time.monotonic()
    poll_backoff = settings.poll_seconds
    drive_changed_at: float | None = None
    retry_at = 0.0
    sync_backoff = 5.0
    last_sync_window: tuple[datetime, datetime] | None = None

    while not stop.is_set():
        now = time.monotonic()
        if now >= next_poll:
            try:
                page_token, changed = api.changes_since(
                    page_token, ignore_between=last_sync_window
                )
                token_store.save(page_token)
                if changed:
                    drive_changed_at = time.monotonic()
                poll_backoff = settings.poll_seconds
                next_poll = time.monotonic() + settings.poll_seconds
            except PageTokenExpired:
                LOG.warning("Drive page token expired; reconciling with a sync")
                try:
                    page_token = api.get_start_page_token()
                    token_store.save(page_token)
                except (DriveApiError, RuntimeError):
                    LOG.exception(
                        "Could not reinitialize Drive polling after page-token expiry"
                    )
                    next_poll = time.monotonic() + poll_backoff
                    poll_backoff = min(poll_backoff * 2, 300.0)
                else:
                    drive_changed_at = time.monotonic()
                    next_poll = time.monotonic() + settings.poll_seconds
            except (DriveApiError, RuntimeError) as exc:
                status = getattr(exc, "status", None)
                if status is None:
                    LOG.error("Drive change check failed")
                else:
                    LOG.error("Drive change check failed (HTTP %d)", status)
                next_poll = time.monotonic() + poll_backoff
                poll_backoff = min(poll_backoff * 2, 300.0)

        local_changed_at = tracker.last_change()
        changed_at = max(
            (
                stamp
                for stamp in (local_changed_at, drive_changed_at)
                if stamp is not None
            ),
            default=None,
        )
        now = time.monotonic()
        if (
            changed_at is not None
            and now >= retry_at
            and now - changed_at >= settings.debounce_seconds
        ):
            sources = []
            if local_changed_at is not None:
                sources.append("Nextcloud")
            if drive_changed_at is not None:
                sources.append("Drive")
            LOG.info(
                "Changes detected in %s; running the sync wrapper",
                " and ".join(sources),
            )
            sync_started = datetime.now(timezone.utc)
            result = sync_wrapper(settings.wrapper)
            if result == 0:
                last_sync_window = (sync_started, datetime.now(timezone.utc))
                tracker.clear()
                drive_changed_at = None
                retry_at = 0.0
                sync_backoff = 5.0
                try:
                    page_token = api.get_start_page_token()
                    token_store.save(page_token)
                except (DriveApiError, RuntimeError):
                    LOG.exception(
                        "Sync succeeded, but the Drive page token could not be refreshed"
                    )
            elif result == WRAPPER_SKIPPED:
                LOG.info("A sync is already running; keeping the change queued")
                retry_at = time.monotonic() + sync_backoff
                sync_backoff = min(sync_backoff * 2, 300.0)
            else:
                LOG.error("Sync wrapper failed with exit status %d", result)
                retry_at = time.monotonic() + sync_backoff
                sync_backoff = min(sync_backoff * 2, 300.0)

        stop.wait(0.5)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    settings = Settings.from_env()
    if not settings.root.is_dir():
        raise SystemExit("The local sync directory is unavailable")
    if not settings.wrapper.is_file():
        raise SystemExit("The sync wrapper is unavailable")
    if settings.poll_seconds <= 0 or settings.debounce_seconds < 0:
        raise SystemExit("Poll and debounce intervals must be positive")

    credentials = OAuthCredentials.from_rclone_config(settings.config)
    api = DriveApi(credentials)
    tracker = LocalChangeTracker()
    observer = Observer()
    observer.schedule(tracker, str(settings.root), recursive=True)
    observer.start()

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop.set())
    signal.signal(signal.SIGINT, lambda _signum, _frame: stop.set())
    LOG.info("Watching local files and polling Drive changes")
    try:
        run_loop(
            settings,
            api,
            PageTokenStore(settings.state_dir / "page-token"),
            tracker,
            stop,
        )
    finally:
        observer.stop()
        observer.join()


if __name__ == "__main__":
    main()
