"""Unit tests for the auth helper's pure pieces.

Deliberately no network: the exchange is verified by hand (a real code in, a
token out) and a test that needs a live OAuth code will rot within a week.
"""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import auth  # noqa: E402


class TestExtractCode(unittest.TestCase):
    def test_bare_code_kept_whole(self):
        code = "4/0Abco6UkrFSNPDx6SMJpVHa_xbXgMwhHt7XVRr0CF_kCAWpeQKHV4fmIiHRh0BVyqcHX_lQ"
        self.assertEqual(auth.extract_code(code), code)

    def test_whole_redirect_url(self):
        url = (
            "http://localhost/?iss=https://accounts.google.com"
            "&code=4/0Abco6UkrFSNPDx6SMJpVHa_xbXgMwhHt7XVRr0CF_kCAWpeQKHV4fmIiHRh0BVyqcHX_lQ"
            "&scope=https://www.googleapis.com/auth/youtube.force-ssl"
        )
        self.assertEqual(
            auth.extract_code(url),
            "4/0Abco6UkrFSNPDx6SMJpVHa_xbXgMwhHt7XVRr0CF_kCAWpeQKHV4fmIiHRh0BVyqcHX_lQ",
        )

    def test_code_with_trailing_scope_param(self):
        # The real paste from the failing redirect carries more params after it.
        text = "code=4/0ABC-123_x&scope=whatever"
        self.assertEqual(auth.extract_code(text), "4/0ABC-123_x")

    def test_quoted_code(self):
        self.assertEqual(auth.extract_code('"4/0ABC"'), "4/0ABC")

    def test_empty_is_empty(self):
        self.assertEqual(auth.extract_code(""), "")
        self.assertEqual(auth.extract_code("   "), "")

    def test_urlencoded_slash_is_decoded(self):
        # A browser may hand over the code percent-encoded.
        self.assertEqual(auth.extract_code("code=4%2F0ABC"), "4/0ABC")


class TestConsentUrl(unittest.TestCase):
    def test_carries_offline_and_forced_consent(self):
        # Without access_type=offline there is no refresh_token at all; without
        # prompt=consent a re-auth for an account that already granted can come
        # back with no refresh_token and burn the trip.
        url = auth.consent_url("cid.apps.googleusercontent.com")
        self.assertIn("access_type=offline", url)
        self.assertIn("prompt=consent", url)
        self.assertIn("redirect_uri=http%3A%2F%2Flocalhost", url)
        self.assertIn("youtube.force-ssl", url)


class TestLoadInstalled(unittest.TestCase):
    def test_installed_block(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"installed": {"client_id": "x"}}, fh)
            path = fh.name
        try:
            self.assertEqual(auth.load_installed(path), {"client_id": "x"})
        finally:
            os.unlink(path)

    def test_web_client_is_refused(self):
        # A web-client secret has different redirect rules; the flow would fail
        # mysteriously later, so refuse up front with the reason.
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"web": {"client_id": "x"}}, fh)
            path = fh.name
        try:
            with self.assertRaises(SystemExit):
                auth.load_installed(path)
        finally:
            os.unlink(path)


class TestWriteToken(unittest.TestCase):
    def test_written_mode_600(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "token.json")
        try:
            auth.write_token(path, {"refresh_token": "r"})
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path) as fh:
                self.assertEqual(json.load(fh), {"refresh_token": "r"})
        finally:
            for name in os.listdir(d):
                os.unlink(os.path.join(d, name))
            os.rmdir(d)

    def test_no_temp_left_behind(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "token.json")
        try:
            auth.write_token(path, {"refresh_token": "r"})
            self.assertEqual(os.listdir(d), ["token.json"])
        finally:
            for name in os.listdir(d):
                os.unlink(os.path.join(d, name))
            os.rmdir(d)


if __name__ == "__main__":
    unittest.main(verbosity=2)
