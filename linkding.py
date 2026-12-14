"""Minimal Linkding REST client for the watch-later queue.

Ported from youtube-to-linkding/linkding.py so the syncs fail the same way.

One API behaviour drives most of this file: **PATCH tag_names REPLACES the tag
set, it does not merge.** Verified against the live instance -- patching
{tag_names: ["a"]} onto a bookmark holding ["a", "b"] leaves only ["a"].
So every tag write here reads the current tags and sends the union, except
where a tag is deliberately being removed.
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

DEFAULT_BASE = "http://myriad-docker:19090"
USER_AGENT = "linkding-to-youtube/0.1"
TIMEOUT = 30


class LinkdingError(RuntimeError):
    pass


class Client:
    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None):
        self.base = (
            base_url
            or os.environ.get("LINKDING_URL_INTERNAL")
            or os.environ.get("LINKDING_URL")
            or DEFAULT_BASE
        ).rstrip("/")
        self.token = token or os.environ.get("LINKDING_TOKEN")
        if not self.token:
            raise LinkdingError(
                "LINKDING_TOKEN is not set. A Linkding REST API token is required."
            )

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Token " + self.token)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            raise LinkdingError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LinkdingError(f"{method} {url} failed: {exc.reason}") from exc

    def queued(self, tag: str = "watch-later") -> List[dict]:
        """Bookmarks in the queue: tagged, still unread, not given up on.

        `unread` is a server-side filter (verified), which is what makes this a
        single query. The `watch-later/failed` exclusion has to happen here
        because Linkding tag filters do not nest -- a /failed suffix is its own
        tag, so it cannot be expressed as a query.
        """
        params = {"q": f"#{tag}", "unread": "yes", "limit": 100}
        bookmarks: List[dict] = []
        offset = 0
        while True:
            params["offset"] = offset
            payload = self._request("GET", "/api/bookmarks/", params)
            results = (payload or {}).get("results") or []
            bookmarks.extend(results)
            if not (payload or {}).get("next") or not results:
                break
            offset += 100

        return [
            b
            for b in bookmarks
            if not any(t.startswith(tag + "/failed") for t in (b.get("tag_names") or []))
        ]

    def patch(self, bookmark_id: int, **fields) -> dict:
        return self._request("PATCH", f"/api/bookmarks/{bookmark_id}/", body=fields)

    def add_tags(self, bookmark: dict, tags: List[str]) -> dict:
        """Union these tags into the bookmark's existing set."""
        current = list(bookmark.get("tag_names") or [])
        merged = current + [t for t in tags if t not in current]
        return self.patch(bookmark["id"], tag_names=merged)

    def mark_done(self, bookmark_id: int) -> dict:
        """Out of the queue: the enqueue succeeded, YouTube owns it from here."""
        return self.patch(bookmark_id, unread=False)

    def give_up(self, bookmark: dict, tag: str, failed_tag: str) -> dict:
        """Terminal state after the retry ceiling.

        `unread` false because it must leave the queue -- retrying forever
        costs an API call every run and never succeeds. The tag is what keeps
        it discoverable, since `unread` alone cannot say "tried and gave up".
        """
        current = list(bookmark.get("tag_names") or [])
        tags = [t for t in current if t != tag] + [failed_tag]
        return self.patch(bookmark["id"], tag_names=tags, unread=False)
