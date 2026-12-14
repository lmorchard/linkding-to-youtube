"""Sync Linkding `watch-later` bookmarks into a YouTube playlist.

Run as a linkding-companion job. One pass, then exit.

Contract (decided in lmorchard-homelab#159):
  - The `unread` flag IS the queue. A bookmark is queued while it is unread.
  - A confirmed enqueue clears `unread`: queueing was the action, YouTube owns
    it from there.
  - A failure leaves `unread` alone so the next run retries.
  - After RETRY_CEILING attempts the bookmark is tagged `watch-later/failed`
    and `unread` is cleared. `unread` alone cannot express "tried and gave up",
    and retrying forever costs an API call every run and never succeeds.

Why a playlist and not Watch Later: the Data API refuses `WL` outright
(playlistOperationUnsupported), so this targets an ordinary playlist the
account owns. See youtube_api.py.
"""

import json
import os
import re
import sys

import linkding
import notify
import youtube_api

TAG = os.environ.get("WATCHLATER_TAG", "watch-later")
FAILED_TAG = TAG + "/failed"
RETRY_CEILING = int(os.environ.get("WATCHLATER_RETRY_CEILING", "3"))
MAX_PER_RUN = int(os.environ.get("WATCHLATER_MAX_PER_RUN", "25"))
STATE_FILE = os.environ.get("WATCHLATER_STATE_FILE", "/data/watchlater-state.json")
DRY_RUN = os.environ.get("WATCHLATER_DRY_RUN", "false").lower() == "true"

# watch?v=ID, youtu.be/ID, /embed/ID, /shorts/ID, /live/ID — the same set the
# feedspool template treats as a video. Query strings are dropped so a
# `&t=90s` or `&list=...` tail cannot produce a bogus id.
_VIDEO_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def video_id(url: str) -> str:
    """Extract a video id from a watch URL, or "" when it is not a video."""
    if not url:
        return ""
    m = _VIDEO_RE.search(url)
    if m:
        return m.group(1)
    # A bookmark may store a bare id in notes, but not in the URL. Ignore it:
    # guessing here would enqueue the wrong thing.
    return ""


def load_state() -> dict:
    try:
        with open(STATE_FILE) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        # A missing or corrupt counter file must not block the queue: treat it
        # as "no attempts yet" and rebuild. Worst case a stubborn item gets a
        # few extra tries.
        return {}


def save_state(state: dict) -> None:
    if DRY_RUN:
        return
    try:
        os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        os.replace(tmp, STATE_FILE)
    except OSError as exc:
        # Losing the counter is survivable; failing the run is not.
        print(f"WARN: could not persist state to {STATE_FILE}: {exc}", file=sys.stderr)


def main() -> int:
    client = linkding.Client()
    yt = youtube_api.Client(
        client_secret_path=os.environ["YT_CLIENT_SECRET"],
        token_path=os.environ["YT_TOKEN"],
        playlist_id=os.environ["YT_PLAYLIST_ID"],
    )

    queued = client.queued(TAG)
    print(f"queued: {len(queued)} bookmark(s) tagged #{TAG} and unread")
    if not queued:
        return 0

    state = load_state()
    added = done_already = failed = skipped = 0
    # Videos retired this run, for the "given up on" alert. Collected rather
    # than alerted per-item so a bad batch produces one message, not twenty.
    retired: list[str] = []

    for bookmark in queued[:MAX_PER_RUN]:
        url = bookmark.get("url", "")
        vid = video_id(url)
        key = vid or url

        if not vid:
            # Not a video URL. The quick-save button only tags videos
            # `watch-later`, so this is a mis-tagged bookmark. Retrying will
            # never help, and leaving it queued forever is worse -- retire it
            # immediately, visibly.
            print(f"SKIP (not a video URL, tagging {FAILED_TAG}): {url}")
            if not DRY_RUN:
                client.give_up(bookmark, TAG, FAILED_TAG)
            retired.append(url)
            state.pop(key, None)
            skipped += 1
            continue

        try:
            existing = yt.playlist_item_ids(vid)
        except (youtube_api.TokenExpired, youtube_api.AuthError):
            # Credential trouble is not this video's fault. Abort the run so a
            # bad grant cannot consume a retry slot for every queued item.
            raise
        except youtube_api.YouTubeError as exc:
            print(f"ERROR checking {vid}: {exc}", file=sys.stderr)
            attempts = state.get(key, 0) + 1
            state[key] = attempts
            if attempts >= RETRY_CEILING:
                print(f"  giving up on {vid} after {attempts} attempts")
                if not DRY_RUN:
                    client.give_up(bookmark, TAG, FAILED_TAG)
                retired.append(vid)
                state.pop(key, None)
                failed += 1
            else:
                print(f"  attempt {attempts}/{RETRY_CEILING}, will retry")
            continue

        if existing:
            # Already in the playlist, so a previous run got it in but died
            # before clearing the flag. Finish the job rather than inserting a
            # duplicate.
            print(f"ALREADY IN PLAYLIST {vid}: clearing queue flag")
            if not DRY_RUN:
                client.mark_done(bookmark["id"])
            state.pop(key, None)
            done_already += 1
            continue

        try:
            yt.add_video(vid)
        except (youtube_api.TokenExpired, youtube_api.AuthError):
            raise
        except youtube_api.YouTubeError as exc:
            if exc.permanent:
                print(f"PERMANENT FAILURE {vid} ({exc.reason}): retiring")
                if not DRY_RUN:
                    client.give_up(bookmark, TAG, FAILED_TAG)
                retired.append(vid)
                state.pop(key, None)
                failed += 1
                continue
            attempts = state.get(key, 0) + 1
            state[key] = attempts
            print(f"RETRYABLE {vid} attempt {attempts}/{RETRY_CEILING}: {exc}")
            if attempts >= RETRY_CEILING:
                print(f"  giving up on {vid} after {attempts} attempts")
                if not DRY_RUN:
                    client.give_up(bookmark, TAG, FAILED_TAG)
                retired.append(vid)
                state.pop(key, None)
                failed += 1
            continue

        print(f"ADDED {vid}")
        if not DRY_RUN:
            client.mark_done(bookmark["id"])
        state.pop(key, None)
        added += 1

    save_state(state)

    print(
        f"--- added={added} already_present={done_already} "
        f"failed={failed} skipped={skipped} remaining={max(0, len(queued) - MAX_PER_RUN)} ---"
    )

    # One alert for the whole batch. Fire-and-forget: a notification that cannot
    # be delivered must not fail a run whose real work succeeded.
    if retired:
        notified = notify.notify_videos_retired(retired)
        print(f"notify: retired alert {'sent' if notified else 'not sent'}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (youtube_api.TokenExpired, youtube_api.AuthError) as exc:
        # Distinct, loud, and actionable. Credential failures are the one class
        # that no amount of retrying fixes.
        print(f"FATAL: {exc}", file=sys.stderr)
        print(
            "Re-auth: run the auth helper against the client secret and copy "
            "the resulting token.json into the mounted secrets directory.",
            file=sys.stderr,
        )
        # Announce it. Fail-open: a broken notifier must not mask the auth
        # failure, and the exit code below carries the real signal either way.
        notified = notify.notify_reauth_needed(str(exc))
        print(f"notify: alert {'sent' if notified else 'not sent'}", file=sys.stderr)
        sys.exit(3)
