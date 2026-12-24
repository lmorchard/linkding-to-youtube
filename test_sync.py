"""Unit tests for the URL parser and the retry ceiling.

Deliberately does not hit the network: the API behaviour is already verified by
hand (WL refused, custom playlist accepted), and a test that needs a live token
will rot.
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sync  # noqa: E402


class TestVideoId(unittest.TestCase):
    def test_watch_forms(self):
        cases = {
            "https://www.youtube.com/watch?v=7OmmY-Xy1J8": "7OmmY-Xy1J8",
            "https://youtube.com/watch?v=7OmmY-Xy1J8": "7OmmY-Xy1J8",
            "https://m.youtube.com/watch?v=7OmmY-Xy1J8": "7OmmY-Xy1J8",
            "http://www.youtube.com/watch?feature=share&v=7OmmY-Xy1J8": "7OmmY-Xy1J8",
            "https://youtu.be/7OmmY-Xy1J8": "7OmmY-Xy1J8",
            "https://youtu.be/7OmmY-Xy1J8?t=42": "7OmmY-Xy1J8",
            "https://www.youtube.com/shorts/7OmmY-Xy1J8": "7OmmY-Xy1J8",
            "https://www.youtube.com/embed/7OmmY-Xy1J8": "7OmmY-Xy1J8",
            "https://www.youtube.com/live/7OmmY-Xy1J8": "7OmmY-Xy1J8",
        }
        for url, want in cases.items():
            with self.subTest(url=url):
                self.assertEqual(sync.video_id(url), want)

    def test_trailing_params_do_not_leak_into_id(self):
        # A &t= or &list= tail must not become part of the id.
        url = "https://www.youtube.com/watch?v=7OmmY-Xy1J8&list=PLabcdef&t=90s"
        self.assertEqual(sync.video_id(url), "7OmmY-Xy1J8")

    def test_rejects_non_video(self):
        for url in (
            "",
            None,
            "https://example.com/post1",
            "https://www.youtube.com/@SomeChannel",
            "https://www.youtube.com/playlist?list=PLabcdef",
            "https://youtu.be/",
        ):
            with self.subTest(url=url):
                self.assertEqual(sync.video_id(url or ""), "")


class TestState(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "state.json")
        self._old = sync.STATE_FILE
        sync.STATE_FILE = self.path

    def tearDown(self):
        sync.STATE_FILE = self._old
        for name in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def test_roundtrip(self):
        sync.save_state({"abc": 2})
        self.assertEqual(sync.load_state(), {"abc": 2})

    def test_missing_state_is_not_an_error(self):
        self.assertEqual(sync.load_state(), {})

    def test_corrupt_state_is_not_an_error(self):
        # A corrupt counter must not block the queue; worst case an item gets
        # a few extra attempts.
        with open(self.path, "w") as fh:
            fh.write("{ this is not json")
        self.assertEqual(sync.load_state(), {})


class TestRetryCeiling(unittest.TestCase):
    def test_ceiling_constant_is_three(self):
        # Recorded decision in #159. If this changes, change the issue too.
        self.assertEqual(sync.RETRY_CEILING, 3)


class TestReauthAlertThrottle(unittest.TestCase):
    """The dead-grant alert must fire once per streak, not once per tick.

    Regression guard: the job exits 3 every hourly tick while the grant is
    dead, so an un-throttled alert produced 24 identical pushes a day.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "state.json")
        self._old_file = sync.STATE_FILE
        self._old_interval = sync.REAUTH_ALERT_INTERVAL_HOURS
        sync.STATE_FILE = self.path

    def tearDown(self):
        sync.STATE_FILE = self._old_file
        sync.REAUTH_ALERT_INTERVAL_HOURS = self._old_interval
        for name in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def test_first_failure_alerts(self):
        self.assertTrue(sync.should_alert_reauth({}))

    def test_second_tick_within_window_is_suppressed(self):
        state = {}
        now = 1_000_000.0
        sync.record_reauth_alert(state, now=now)
        self.assertFalse(sync.should_alert_reauth(state, now=now + 3600))

    def test_alerts_again_after_interval(self):
        state = {}
        now = 1_000_000.0
        sync.record_reauth_alert(state, now=now)
        self.assertTrue(sync.should_alert_reauth(state, now=now + 24 * 3600 + 1))

    def test_record_persists_so_next_process_sees_it(self):
        # Each run is a fresh container; an in-memory stamp would not survive.
        state = {}
        now = 1_000_000.0
        sync.record_reauth_alert(state, now=now)
        self.assertFalse(sync.should_alert_reauth(sync.load_state(), now=now + 60))

    def test_success_clears_so_next_breakage_alerts_at_once(self):
        state = {}
        sync.record_reauth_alert(state, now=1_000_000.0)
        self.assertTrue(sync.clear_reauth_alert(state))
        self.assertTrue(sync.should_alert_reauth(state, now=1_000_060.0))

    def test_clear_is_a_noop_when_nothing_stamped(self):
        self.assertFalse(sync.clear_reauth_alert({}))

    def test_zero_interval_disables_throttle(self):
        # Escape hatch for debugging: restore the old every-run behaviour.
        sync.REAUTH_ALERT_INTERVAL_HOURS = 0
        state = {}
        sync.record_reauth_alert(state, now=1_000_000.0)
        self.assertTrue(sync.should_alert_reauth(state, now=1_000_001.0))

    def test_throttle_key_cannot_collide_with_a_video_id(self):
        # Every other key in this file is an 11-char video id.
        self.assertFalse(sync._ID_RE.match(sync._ALERT_KEY))
        self.assertNotEqual(sync.video_id(""), sync._ALERT_KEY)


if __name__ == "__main__":
    unittest.main(verbosity=2)
