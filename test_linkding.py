"""Verify the retirement path against a stub Linkding server.

This exists because the alternative -- seeding a bookmark into the real
instance and reading the API token over ssh -- moves credentials between hosts
to test code that does not need them moved. A local stub exercises the same
code path (`linkding.Client.give_up`) and asserts the exact wire format, with
no production writes and no secrets.

Wire format matters here specifically: PATCH tag_names REPLACES the tag set,
so give_up must send the full desired list -- `watch-later` removed,
`watch-later/failed` added -- plus `unread: false`. Sending the wrong set would
silently drop unrelated tags.
"""

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import linkding  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    """Records requests and replays canned responses."""

    received: list = []
    responses: dict = {}

    def log_message(self, *args):  # silence test output
        pass

    def _record(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        type(self).received.append((method, self.path, body))

        key = f"{method} {self.path}"
        payload = type(self).responses.get(key, {})
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._record("GET")

    def do_PATCH(self):
        self._record("PATCH")


class TestGiveUp(unittest.TestCase):
    def setUp(self):
        _Handler.received = []
        _Handler.responses = {}
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]
        self.client = linkding.Client(base_url=f"http://127.0.0.1:{port}", token="stub")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_give_up_replaces_tag_set_and_clears_unread(self):
        bookmark = {
            "id": 42,
            "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
            "tag_names": ["watch-later", "some-other-tag"],
            "unread": True,
        }
        self.client.give_up(bookmark, "watch-later", "watch-later/failed")

        self.assertEqual(len(_Handler.received), 1)
        method, path, body = _Handler.received[0]
        self.assertEqual(method, "PATCH")
        self.assertEqual(path, "/api/bookmarks/42/")

        # out of the queue
        self.assertFalse(body["unread"])
        # failed tag added, source tag removed
        self.assertIn("watch-later/failed", body["tag_names"])
        self.assertNotIn("watch-later", body["tag_names"])
        # unrelated tags must survive: tag_names replaces, so a careless
        # implementation would drop this one
        self.assertIn("some-other-tag", body["tag_names"])

    def test_mark_done_clears_unread_without_touching_tags(self):
        self.client.mark_done(7)
        method, path, body = _Handler.received[0]
        self.assertEqual(method, "PATCH")
        self.assertEqual(path, "/api/bookmarks/7/")
        self.assertFalse(body["unread"])
        # A successful enqueue must not rewrite the tag set.
        self.assertNotIn("tag_names", body)

    def test_add_tags_unions_with_existing(self):
        bookmark = {"id": 9, "tag_names": ["keep-me"]}
        self.client.add_tags(bookmark, ["watch-later/failed"])
        _, _, body = _Handler.received[0]
        self.assertEqual(sorted(body["tag_names"]), ["keep-me", "watch-later/failed"])


class TestQueuedFilter(unittest.TestCase):
    def setUp(self):
        _Handler.received = []
        _Handler.responses = {
            "GET /api/bookmarks/?q=%23watch-later&unread=yes&limit=100&offset=0": {
                "count": 3,
                "next": None,
                "results": [
                    {"id": 1, "url": "u1", "tag_names": ["watch-later"]},
                    {"id": 2, "url": "u2", "tag_names": ["watch-later", "watch-later/failed"]},
                    {"id": 3, "url": "u3", "tag_names": ["watch-later"]},
                ],
            }
        }
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        port = self.server.server_address[1]
        self.client = linkding.Client(base_url=f"http://127.0.0.1:{port}", token="stub")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_failed_tag_excluded_client_side(self):
        # Tag filters do not nest, so the exclusion has to happen in code.
        queued = self.client.queued("watch-later")
        self.assertEqual([b["id"] for b in queued], [1, 3])


if __name__ == "__main__":
    unittest.main(verbosity=2)
