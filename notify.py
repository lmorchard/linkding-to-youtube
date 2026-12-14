"""Loud notification when the YouTube grant dies.

The reason this exists: a consumer Google account can only use the External
user type, and External + Testing expires refresh tokens after 7 days.
Publishing the app would need Google verification for `youtube.force-ssl`, and
Internal (which never expires) needs a Workspace domain this account does not
have. So re-auth is a recurring chore, and a chore that fails silently is a
chore nobody remembers.

Design constraints, mirroring decafclaw's scripts/notify_failure.py:

* **Standalone, standard library only.** Runs in a bare python:alpine job
  container; no application imports.
* **Fail-open.** A notifier that raises turns one failure into two. Every error
  path logs and returns False. The caller exits non-zero regardless, so a
  notification failure can never mask the real problem.
* **Optional.** With no ntfy configuration the job behaves exactly as before:
  exit 3 and a loud stderr line. Alerting is an improvement, not a dependency.
"""

import json
import os
import sys
import urllib.error
import urllib.request

# Priority 4 ("high") buzzes a phone without the DND override that 5 ("urgent")
# carries. A dead token breaks a convenience queue; it does not need to wake
# anybody at 03:00.
PRIORITY = 4


def _channel() -> dict | None:
    """Read ntfy settings from the environment, or None when unconfigured.

    The pipeline passes these through from the stack .env rather than reading
    agent config.json, because this runs in an isolated job container with no
    access to the agent's home.
    """
    server = (os.environ.get("NTFY_SERVER_URL") or "").strip()
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    token = (os.environ.get("NTFY_ACCESS_TOKEN") or "").strip()
    if not (server and topic and token):
        return None
    return {"server_url": server, "topic": topic, "access_token": token}


def _publish_url(server_url: str) -> str:
    """ntfy's JSON API wants the server root, not {server}/{topic}.

    Posting JSON to /topic makes ntfy skip JSON parsing and treat the body as
    literal text, rendering a JSON blob with no title or priority.
    """
    return server_url.rstrip("/") + "/"


def publish(channel: dict, title: str, message: str, timeout: float = 10.0) -> bool:
    payload = json.dumps(
        {
            "topic": channel["topic"],
            "title": title,
            "message": message,
            "priority": PRIORITY,
            "tags": ["key"],
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        _publish_url(channel["server_url"]),
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {channel['access_token']}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        # Never let a rejected notification hide the auth failure behind it.
        print(f"ntfy rejected the alert: {exc.code} {exc.reason}", file=sys.stderr)
        return False
    except (OSError, ValueError) as exc:
        print(f"could not reach ntfy: {exc}", file=sys.stderr)
        return False
    return True


def _channel_or_warn() -> dict | None:
    channel = _channel()
    if channel is None:
        print(
            "notify: ntfy not configured (NTFY_SERVER_URL/TOPIC/ACCESS_TOKEN); "
            "skipping alert",
            file=sys.stderr,
        )
    return channel


def notify_reauth_needed(detail: str = "") -> bool:
    """Announce that the YouTube refresh token is dead.

    Returns False when unconfigured or undeliverable. The caller must not treat
    that as success: the job still exits 3 so the orchestrator's own failure
    accounting sees it.
    """
    channel = _channel_or_warn()
    if channel is None:
        return False

    title = "feedspool watch-later: re-auth needed"
    body = (
        "The YouTube refresh token was rejected (invalid_grant).\n\n"
        "The linkding-to-youtube job is paused until it is replaced; no videos "
        "have been marked failed, so the queue is intact.\n\n"
        "Re-run the auth helper and drop the new token.json into the secrets "
        "mount."
    )
    if detail:
        body += f"\n\nDetail: {detail}"
    return publish(channel, title, body)


def notify_videos_retired(retired: list[str]) -> bool:
    """Announce videos that were given up on this run.

    Without this, `watch-later/failed` accumulates in silence: the unread flag
    is cleared, so nothing in the queue surfaces it, and no other step reads
    that tag. A video can be retired for a genuinely transient reason that
    outlasted three attempts, and nobody would know it never arrived.

    Only fires when something actually retired, so a healthy hourly run stays
    quiet.
    """
    if not retired:
        return True  # nothing to say; not a failure
    channel = _channel_or_warn()
    if channel is None:
        return False

    count = len(retired)
    title = f"feedspool watch-later: {count} video(s) given up on"
    shown = "\n".join(f"- https://www.youtube.com/watch?v={vid}" for vid in retired[:10])
    more = "" if count <= 10 else f"\n…and {count - 10} more"
    body = (
        f"{count} video(s) failed to enqueue after the retry ceiling and were "
        f"tagged watch-later/failed:\n\n{shown}{more}\n\n"
        "They are out of the queue but still in Linkding. Remove the tag to "
        "retry them."
    )
    return publish(channel, title, body)
