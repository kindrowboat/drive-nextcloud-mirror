import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from datetime import timedelta

from drive_mirror import (
    DriveApi,
    LocalChangeTracker,
    OAuthCredentials,
    PageTokenStore,
    Settings,
    WRAPPER_SKIPPED,
    is_excluded_path,
    run_loop,
    run_wrapper,
)


class FakeResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return self.payload


class DriveApiTests(unittest.TestCase):
    def test_paginates_changes_until_new_start_token(self):
        responses = iter(
            [
                {"changes": [{"fileId": "one"}], "nextPageToken": "page-2"},
                {"changes": [], "newStartPageToken": "next-start"},
            ]
        )
        requested_tokens = []

        def opener(request, timeout):
            self.assertEqual(timeout, 30)
            requested_tokens.append(
                parse_qs(urlparse(request.full_url).query)["pageToken"][0]
            )
            return FakeResponse(next(responses))

        credentials = OAuthCredentials(
            "id",
            "secret",
            "refresh",
            "access",
            datetime.max.replace(tzinfo=timezone.utc),
        )
        api = DriveApi(credentials, opener)

        self.assertEqual(api.changes_since("start"), ("next-start", True))
        self.assertEqual(requested_tokens, ["start", "page-2"])

    def test_empty_change_list_is_not_dirty(self):
        def opener(_request, timeout):
            self.assertEqual(timeout, 30)
            return FakeResponse({"changes": [], "newStartPageToken": "same"})

        credentials = OAuthCredentials(
            "id", "secret", "refresh", "access", datetime.max.replace(tzinfo=timezone.utc)
        )
        self.assertEqual(
            DriveApi(credentials, opener).changes_since("start"), ("same", False)
        )

    def test_expired_access_token_is_refreshed_without_persisting_secrets(self):
        body = {}

        def opener(request, timeout):
            self.assertEqual(timeout, 30)
            body.update(parse_qs(request.data.decode()))
            return FakeResponse({"access_token": "fresh-access", "expires_in": 3600})

        credentials = OAuthCredentials(
            "fake-client",
            "fake-secret",
            "fake-refresh",
            "old-access",
            datetime(2000, 1, 1, tzinfo=timezone.utc),
        )

        self.assertEqual(credentials.valid_access_token(opener), "fresh-access")
        self.assertNotIn("fake-secret", repr(credentials))
        self.assertEqual(body["client_secret"], ["fake-secret"])
        self.assertEqual(credentials.refresh_token, "fake-refresh")


class LocalStateTests(unittest.TestCase):
    def test_page_token_is_saved_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / "page-token"
            store = PageTokenStore(path)
            store.save("opaque-page-token")

            self.assertEqual(store.load(), "opaque-page-token")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_nextcloud_state_files_are_ignored(self):
        self.assertTrue(is_excluded_path("/tmp/.sync_example.db"))
        self.assertTrue(is_excluded_path("/tmp/.sync_example.db-wal"))
        self.assertTrue(is_excluded_path("/tmp/.nextcloudsync.log"))
        self.assertFalse(is_excluded_path("/tmp/notes.md"))

    def test_local_tracker_tracks_moves_and_can_clear(self):
        tracker = LocalChangeTracker()
        event = type(
            "MoveEvent",
            (),
            {
                "src_path": "/tmp/old.md",
                "dest_path": "/tmp/new.md",
                "event_type": "moved",
                "is_directory": False,
            },
        )()
        tracker.on_any_event(event)

        self.assertIsNotNone(tracker.last_change())
        tracker.clear()
        self.assertIsNone(tracker.last_change())

    def test_ignored_state_and_directory_metadata_do_not_mark_dirty(self):
        tracker = LocalChangeTracker()
        state_file_event = type(
            "StateEvent",
            (),
            {
                "src_path": "/tmp/.sync_client.db-wal",
                "dest_path": "",
                "event_type": "modified",
                "is_directory": False,
            },
        )()
        directory_event = type(
            "DirectoryEvent",
            (),
            {
                "src_path": "/tmp/Nextcloud",
                "dest_path": "",
                "event_type": "modified",
                "is_directory": True,
            },
        )()

        tracker.on_any_event(state_file_event)
        tracker.on_any_event(directory_event)

        self.assertIsNone(tracker.last_change())

    def test_local_and_drive_changes_trigger_one_wrapper_run(self):
        class FakeApi:
            start_count = 0

            def get_start_page_token(self):
                self.start_count += 1
                return f"start-{self.start_count}"

            def changes_since(self, token, ignore_between=None):
                if token == "start-1":
                    return "after-change", True
                return token, False

        class StopOnFirstWait:
            def __init__(self):
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _timeout):
                self.stopped = True
                return True

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            api = FakeApi()
            sync_calls = []
            store = PageTokenStore(directory / "state" / "page-token")
            settings = Settings(
                root=directory,
                wrapper=directory / "wrapper",
                state_dir=directory / "state",
                config=directory / "config",
                debounce_seconds=0,
            )

            tracker = LocalChangeTracker()
            tracker.on_any_event(
                type(
                    "LocalEvent",
                    (),
                    {
                        "src_path": str(directory / "note.md"),
                        "dest_path": "",
                        "event_type": "modified",
                        "is_directory": False,
                    },
                )()
            )

            run_loop(
                settings,
                api,
                store,
                tracker,
                StopOnFirstWait(),
                sync_wrapper=lambda _wrapper: sync_calls.append("start") or 0,
            )

            self.assertEqual(sync_calls, ["start"])
            self.assertEqual(api.start_count, 2)
            self.assertEqual(store.load(), "start-2")

    def test_wrapper_reports_lock_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "wrapper"
            wrapper.write_text(
                "#!/bin/sh\nprintf 'skipped\\n' > \"$DRIVE_SYNC_RESULT_FILE\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o700)

            self.assertEqual(run_wrapper(wrapper), WRAPPER_SKIPPED)

    def test_lock_skip_keeps_local_change_queued(self):
        class FakeApi:
            def get_start_page_token(self):
                return "start"

            def changes_since(self, token, ignore_between=None):
                return token, False

        class StopOnFirstWait:
            def __init__(self):
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _timeout):
                self.stopped = True
                return True

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            tracker = LocalChangeTracker()
            tracker.on_any_event(
                type(
                    "LocalEvent",
                    (),
                    {
                        "src_path": str(directory / "note.md"),
                        "dest_path": "",
                        "event_type": "modified",
                        "is_directory": False,
                    },
                )()
            )

            run_loop(
                Settings(
                    root=directory,
                    wrapper=directory / "wrapper",
                    state_dir=directory / "state",
                    config=directory / "config",
                    debounce_seconds=0,
                ),
                FakeApi(),
                PageTokenStore(directory / "state" / "page-token"),
                tracker,
                StopOnFirstWait(),
                sync_wrapper=lambda _wrapper: WRAPPER_SKIPPED,
            )

            self.assertIsNotNone(tracker.last_change())

    def test_sync_generated_local_event_does_not_trigger_a_second_sync(self):
        class FakeApi:
            def __init__(self):
                self.start_count = 0

            def get_start_page_token(self):
                self.start_count += 1
                return f"start-{self.start_count}"

            def changes_since(self, token, ignore_between=None):
                return token, False

        class StopAfterTwoWaits:
            def __init__(self):
                self.wait_count = 0
                self.stopped = False

            def is_set(self):
                return self.stopped

            def wait(self, _timeout):
                self.wait_count += 1
                self.stopped = self.wait_count >= 2
                return self.stopped

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            tracker = LocalChangeTracker()
            tracker.on_any_event(
                type(
                    "LocalEvent",
                    (),
                    {
                        "src_path": str(directory / "user-change.md"),
                        "dest_path": "",
                        "event_type": "modified",
                        "is_directory": False,
                    },
                )()
            )
            sync_calls = []

            def fake_sync(_wrapper):
                sync_calls.append("start")
                tracker.on_any_event(
                    type(
                        "SyncEvent",
                        (),
                        {
                            "src_path": str(directory / "sync-change.md"),
                            "dest_path": "",
                            "event_type": "modified",
                            "is_directory": False,
                        },
                    )()
                )
                return 0

            run_loop(
                Settings(
                    root=directory,
                    wrapper=directory / "wrapper",
                    state_dir=directory / "state",
                    config=directory / "config",
                    debounce_seconds=0,
                ),
                FakeApi(),
                PageTokenStore(directory / "state" / "page-token"),
                tracker,
                StopAfterTwoWaits(),
                sync_wrapper=fake_sync,
            )

            self.assertEqual(sync_calls, ["start"])
            self.assertIsNone(tracker.last_change())


class SyncEchoTests(unittest.TestCase):
    def _api(self, changes):
        def opener(_request, timeout):
            return FakeResponse({"changes": changes, "newStartPageToken": "next"})

        credentials = OAuthCredentials(
            "id", "secret", "refresh", "access", datetime.max.replace(tzinfo=timezone.utc)
        )
        return DriveApi(credentials, opener)

    def test_changes_inside_the_last_sync_are_ignored(self):
        window = (
            datetime(2026, 12, 8, 20, 27, 51, tzinfo=timezone.utc),
            datetime(2026, 12, 8, 20, 30, 18, tzinfo=timezone.utc),
        )
        api = self._api(
            [
                {"fileId": "folder", "time": "2026-12-08T20:30:19.000Z"},
                {"fileId": "trashed", "time": "2026-12-08T20:30:20.123Z"},
            ]
        )
        self.assertEqual(api.changes_since("start", ignore_between=window), ("next", False))

    def test_changes_after_the_last_sync_still_count(self):
        window = (
            datetime(2026, 12, 8, 20, 27, 51, tzinfo=timezone.utc),
            datetime(2026, 12, 8, 20, 30, 18, tzinfo=timezone.utc),
        )
        api = self._api(
            [
                {"fileId": "echo", "time": "2026-12-08T20:30:19.000Z"},
                {"fileId": "gemini", "time": "2026-12-08T20:31:00.000Z"},
            ]
        )
        self.assertEqual(api.changes_since("start", ignore_between=window), ("next", True))

    def test_changes_without_a_window_or_time_count(self):
        self.assertEqual(
            self._api([{"fileId": "one", "time": "2026-12-08T20:30:19Z"}]).changes_since("s"),
            ("next", True),
        )
        window = (datetime.now(timezone.utc) - timedelta(minutes=1), datetime.now(timezone.utc))
        self.assertEqual(
            self._api([{"fileId": "no-time"}]).changes_since("s", ignore_between=window),
            ("next", True),
        )

    def test_run_loop_passes_the_finished_sync_window_to_the_next_poll(self):
        windows = []

        class FakeApi:
            def get_start_page_token(self):
                return "start"

            def changes_since(self, token, ignore_between=None):
                windows.append(ignore_between)
                # Drive reports a change only before any sync has run.
                return token, ignore_between is None

        class StopAfterTwoWaits:
            def __init__(self):
                self.wait_count = 0

            def is_set(self):
                return self.wait_count >= 2

            def wait(self, _timeout):
                self.wait_count += 1
                time.sleep(0.01)  # let the next poll come due
                return self.is_set()

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            sync_calls = []

            def fake_sync(_wrapper):
                sync_calls.append("run")
                return 0

            run_loop(
                Settings(
                    root=directory,
                    wrapper=directory / "wrapper",
                    state_dir=directory / "state",
                    config=directory / "config",
                    poll_seconds=0.0001,
                    debounce_seconds=0,
                ),
                FakeApi(),
                PageTokenStore(directory / "state" / "page-token"),
                LocalChangeTracker(),
                StopAfterTwoWaits(),
                sync_wrapper=fake_sync,
            )

        self.assertEqual(sync_calls, ["run"])
        self.assertIsNone(windows[0])
        started, finished = windows[-1]
        self.assertLessEqual(started, finished)


if __name__ == "__main__":
    unittest.main()
