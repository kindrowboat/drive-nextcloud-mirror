# Nextcloud Drive mirror daemon

This daemon watches a local directory and polls the Google Drive Changes API.
After either side has been quiet for 15 seconds, it runs an existing sync
wrapper. The wrapper remains responsible for the actual bidirectional sync.

The Drive page token is stored under the user's state directory with
user-only permissions. OAuth credentials are read at runtime from the
configured rclone INI file and are never written by this program. Logs do not
include tokens, file names, or response bodies.

The poll interval is five seconds. Drive's Changes API does not provide a
long-poll request. Push notifications require a reachable HTTPS webhook and
periodic channel renewal, so this daemon uses polling instead. The periodic
sync timer should remain enabled as a safety net.

To run locally, install `requirements.txt` in a virtual environment and run
`python drive_mirror.py`. The defaults are `~/Nextcloud`, the
`nextcloud-drive-sync` executable under `~/.local/bin`, the standard rclone
config path, and a state directory under `~/.local/state`. Runtime paths and
timing can be overridden with `DRIVE_MIRROR_ROOT`,
`DRIVE_MIRROR_WRAPPER`, `DRIVE_MIRROR_STATE`, `DRIVE_MIRROR_CONFIG`,
`DRIVE_MIRROR_POLL_SECONDS`, and `DRIVE_MIRROR_DEBOUNCE_SECONDS`.

The daemon itself does not sync files and should first be tested with a
scratch directory and a harmless test wrapper.
