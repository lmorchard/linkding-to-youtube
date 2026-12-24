"""YouTube Data API v3 client: playlist writes only.

Scope is youtube.force-ssl, nothing else. No read of watch history, no upload.

The reason this exists at all: the Data API cannot write to the special `WL`
playlist. Verified against the live API --

    POST /youtube/v3/playlistItems {"snippet":{"playlistId":"WL",...}}
    -> HTTP 400, reason=playlistOperationUnsupported
       "The API does not support the ability to insert videos into the
        specified playlist."

so this writes to an ordinary playlist the account owns instead. Same Library
shelf on TV and mobile clients; no browser automation, no CDP, no workstation
that has to be awake.
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple

TOKEN_URI = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
TIMEOUT = 30

# Reasons that mean "this video will never be addable", as opposed to a
# transient fault worth retrying. Retrying a deleted video 3 times a run is
# pure noise; the first two attempts are enough to be sure.
PERMANENT_REASONS = frozenset(
    {
        "videoNotFound",
        "playlistItemNotAccessible",
        "forbidden",
        "invalidVideoId",
        "videoRemoved",
        "privateVideo",
    }
)


class YouTubeError(RuntimeError):
    def __init__(self, message: str, status: int, reason: str, permanent: bool):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.permanent = permanent


class TransientError(YouTubeError):
    """Worth another attempt later (5xx, quota, rate limit)."""


class AuthError(YouTubeError):
    """Credentials rejected (401).

    Distinct from TransientError because retrying will not help and, more
    importantly, this must not consume a per-video retry slot: one bad grant
    would otherwise burn an attempt for every item in the queue and retire all
    of them as failed.
    """


class TokenExpired(RuntimeError):
    """The refresh grant is gone: consent must be redone.

    Testing-mode OAuth clients expire refresh tokens after 7 days. This is a
    distinct class so the caller can say "re-auth needed" and exit rather than
    burning the whole queue as permanent failures.
    """


class Client:
    def __init__(
        self,
        client_secret_path: str,
        token_path: str,
        playlist_id: str,
    ):
        self.client_secret_path = client_secret_path
        self.token_path = token_path
        self.playlist_id = playlist_id
        self._token: Optional[str] = None

    # -- auth ---------------------------------------------------------------

    def _load(self, path: str) -> dict:
        with open(path) as fh:
            return json.load(fh)

    def _client(self) -> dict:
        raw = self._load(self.client_secret_path)
        for shape in ("installed", "web"):
            if shape in raw:
                return raw[shape]
        raise RuntimeError(f"{self.client_secret_path}: no client section found")

    def _save_token(self, tok: dict) -> None:
        """Persist a refreshed access token, if the mount allows it.

        The production mount is read-only on purpose, so this normally cannot
        write and must not care: the in-memory token is what the run uses, and
        the refresh grant is the durable credential. A read-only failure here
        is expected, not an error.
        """
        try:
            fd = os.open(self.token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(tok, fh, indent=2)
        except OSError:
            pass

    def _refresh(self) -> str:
        tok = self._load(self.token_path)
        refresh = tok.get("refresh_token")
        if not refresh:
            raise TokenExpired(f"{self.token_path}: no refresh_token; re-run auth")
        client = self._client()
        body = urllib.parse.urlencode(
            {
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "refresh_token": refresh,
                "grant_type": "refresh_token",
            }
        ).encode()
        req = urllib.request.Request(
            TOKEN_URI,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                fresh = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            # invalid_grant means the refresh token is dead, not that the
            # request was malformed. Only that one triggers the re-auth path.
            if "invalid_grant" in detail:
                raise TokenExpired(
                    "refresh token rejected (invalid_grant). The OAuth client is "
                    "in Testing mode, where refresh tokens expire after 7 days; "
                    "re-run auth and replace token.json. Publishing the app is "
                    "not an option here: it needs Google verification for the "
                    "sensitive youtube.force-ssl scope."
                ) from None
            raise YouTubeError(
                f"token refresh failed: HTTP {exc.code} {detail}",
                exc.code,
                "tokenRefresh",
                False,
            ) from None
        tok["access_token"] = fresh["access_token"]
        self._save_token(tok)
        self._token = fresh["access_token"]
        return self._token

    # Why this is not "try the cached token, else refresh":
    #
    # The secrets mount is read-only, so a refreshed token can never be written
    # back. A run that trusted the cached access_token would use the same value
    # on every invocation, and once it goes stale (an hour after auth) every
    # call 401s forever -- the job looks healthy, reports attempts, and never
    # adds a video.
    #
    # Always refresh instead. The refresh grant is the durable credential; the
    # cached access_token is only useful to something that can rewrite the file,
    # which this deliberately cannot.
    def token(self) -> str:
        if self._token:
            return self._token
        return self._refresh()

    def invalidate(self) -> None:
        """Drop the in-memory access token so the next call refreshes.

        Called on 401: the token can expire mid-run on a long pass, and
        replaying it would fail every remaining item.
        """
        self._token = None

    # -- api ----------------------------------------------------------------

    def _call(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        url = API + path
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token())
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {}
            err = parsed.get("error", {})
            errors = err.get("errors") or [{}]
            reason = errors[0].get("reason") or err.get("status") or "unknown"
            message = err.get("message") or raw[:300]

            # 401 means the access token went stale. Drop it so the next call
            # refreshes rather than replaying a dead token, and mark this as a
            # credential problem rather than a per-video fault -- otherwise a
            # bad grant burns a retry slot for every item in the queue.
            if exc.code == 401:
                self.invalidate()
                raise AuthError(
                    f"{method} {path} -> HTTP 401 (credentials rejected)",
                    401,
                    "authError",
                    False,
                ) from None

            permanent = reason in PERMANENT_REASONS
            transient = exc.code >= 500 or reason in {
                "quotaExceeded",
                "rateLimitExceeded",
                "backendError",
            }
            cls = YouTubeError if (permanent or not transient) else TransientError
            raise cls(
                f"{method} {path} -> HTTP {exc.code} reason={reason}: {message}",
                exc.code,
                reason,
                permanent,
            ) from None

    def add_video(self, video_id: str) -> dict:
        return self._call(
            "POST",
            "/playlistItems?part=snippet",
            {
                "snippet": {
                    "playlistId": self.playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                }
            },
        )

    def playlist_item_ids(self, video_id: str) -> list:
        """Existing items for a video, so a re-add can be skipped as a duplicate."""
        params = urllib.parse.urlencode(
            {
                "part": "id",
                "playlistId": self.playlist_id,
                "videoId": video_id,
                "maxResults": "5",
            }
        )
        return (self._call("GET", f"/playlistItems?{params}") or {}).get("items") or []
