import json
import shlex
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from drive_mirror import (
    DriveApi,
    LocalChangeTracker,
    OAuthCredentials,
    PageTokenStore,
    Settings,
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

    def test_drive_changes_trigger_one_sync_then_reset_the_page_token(self):
        class FakeApi:
            start_count = 0

            def get_start_page_token(self):
                self.start_count += 1
                return f"start-{self.start_count}"

            def changes_since(self, token):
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
            marker = directory / "wrapper-ran"
            wrapper = directory / "wrapper"
            wrapper.write_text(
                f"#!/bin/sh\nprintf x >> {shlex.quote(str(marker))}\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o700)
            api = FakeApi()
            store = PageTokenStore(directory / "state" / "page-token")
            settings = Settings(
                root=directory,
                wrapper=wrapper,
                state_dir=directory / "state",
                config=directory / "config",
                debounce_seconds=0,
            )

            run_loop(settings, api, store, LocalChangeTracker(), StopOnFirstWait())

            self.assertEqual(marker.read_text(encoding="utf-8"), "x")
            self.assertEqual(api.start_count, 2)
            self.assertEqual(store.load(), "start-2")

    def test_wrapper_reports_lock_skip_to_the_daemon(self):
        with tempfile.TemporaryDirectory() as tmp:
            wrapper = Path(tmp) / "wrapper"
            wrapper.write_text(
                "#!/bin/sh\nprintf 'skipped\\n' > \"$DRIVE_SYNC_RESULT_FILE\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o700)

            self.assertEqual(run_wrapper(wrapper), 75)


if __name__ == "__main__":
    unittest.main()
