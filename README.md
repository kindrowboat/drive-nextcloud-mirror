# Nextcloud Drive mirror daemon

This daemon watches a local directory and polls the Google Drive Changes API.
After either side has been quiet for 15 seconds, it runs the existing sync
wrapper; it does not run bisync directly. The wrapper's `flock` prevents
overlapping runs and reports when a sync is already running, so the daemon
keeps that change queued and retries. The systemd timer remains enabled as a
safety net.

A sync's own writes don't start another sync. Local events during a sync are
cleared when it finishes. Drive's change feed can list a sync's writes only
after the sync has finished, so Drive changes that Google timestamps inside
the last sync's run (give or take five seconds) are ignored. The cost: a
Drive edit made while a sync is running waits for the timer.

The Drive page token is stored under the user's state directory with
user-only permissions. OAuth credentials are read at runtime from the
configured rclone INI file and are never written by this program. Logs do not
include tokens, file names, or response bodies.

The poll interval is five seconds. Drive's Changes API does not provide a
long-poll request. Push notifications require a reachable HTTPS webhook and
periodic channel renewal, so this daemon uses polling instead. The periodic
sync timer should remain enabled as a safety net.

The dots unit `drive-sync-daemon` deploys this as a systemd user service,
alongside the sync timer. It creates a virtual environment from
`requirements.txt`; run the tests with `.venv/bin/python -m unittest -v`.
The defaults are `~/Nextcloud`, `~/.local/bin/nextcloud-drive-sync`, the
standard rclone config path, and a state directory under `~/.local/state`.
Runtime paths and timing can be overridden with `DRIVE_MIRROR_ROOT`,
`DRIVE_MIRROR_WRAPPER`, `DRIVE_MIRROR_STATE`, `DRIVE_MIRROR_CONFIG`,
`DRIVE_MIRROR_POLL_SECONDS`, and `DRIVE_MIRROR_DEBOUNCE_SECONDS`.

The daemon invokes the existing wrapper and never runs bisync directly. Tests
inject a fake wrapper and do not touch the live Nextcloud folder or Drive.
