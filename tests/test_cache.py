import gzip
import io
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from free_model_cache import Cache, default_dir  # noqa: E402

URL = "https://example.invalid/feed?key=SECRETQUERY"
DAY = 24 * 3600


def headers(values):
    message = Message()
    for key, value in values.items():
        message[key] = value
    return message


class Response(io.BytesIO):
    def __init__(self, body=b"", status=200, **hdrs):
        super().__init__(body)
        self.status = status
        self.headers = headers({k.replace("_", "-"): v for k, v in hdrs.items()})


def http_error(code, body=b"", **hdrs):
    return urllib.error.HTTPError(
        URL, code, "x", headers({k.replace("_", "-"): v for k, v in hdrs.items()}), io.BytesIO(body)
    )


class Opener:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class CacheTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name) / "cache"
        self.now = 1_000_000.0
        self.sleeps = []

    def cache(self, **kwargs):
        return Cache(self.dir, clock=lambda: self.now, sleep=self.sleeps.append, **kwargs)

    def get(self, opener, policy="scores", ttl=3600, cache=None, **kwargs):
        return (cache or self.cache()).get("src", URL, policy, ttl, opener=opener, **kwargs)

    def test_scores_fresh_for_ttl(self):
        self.get(Opener(Response(b"one")))
        self.now += 100
        entry = self.get(Opener())
        self.assertEqual((entry.body, entry.stale, entry.age), (b"one", False, 100))
        self.now += 3600
        self.assertEqual(self.get(Opener(Response(b"two"))).body, b"two")

    def test_scores_stale_on_error_up_to_seven_days(self):
        self.get(Opener(Response(b"one")))
        self.now += 6 * DAY
        entry = self.get(Opener(http_error(401)))
        self.assertEqual((entry.body, entry.stale, entry.age), (b"one", True, 6 * DAY))
        self.assertIn("HTTP 401", entry.error)
        self.now += 2 * DAY
        with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
            self.get(Opener(http_error(401)))

    def test_prices_never_served_on_error(self):
        self.get(Opener(Response(b"free", ETag='"a"')), "prices")
        with self.assertRaises(RuntimeError):
            self.get(Opener(http_error(500), http_error(500)), "prices")

    def test_prices_revalidate_with_304(self):
        self.get(Opener(Response(b"free", ETag='"a"', Last_Modified="then")), "prices")
        self.now += 50
        for not_modified in (http_error(304), Response(status=304)):
            opener = Opener(not_modified)
            entry = self.get(opener, "prices")
            self.assertEqual((entry.body, entry.stale), (b"free", False))
            self.assertEqual((entry.fetched_unix, entry.validated_unix), (1_000_000, 1_000_050))
            sent = opener.requests[0]
            self.assertEqual(sent.get_header("Cache-control"), "no-cache")
            self.assertEqual(sent.get_header("If-none-match"), '"a"')
            self.assertEqual(sent.get_header("If-modified-since"), "then")

    def test_refresh_sends_no_validators(self):
        self.get(Opener(Response(b"one", ETag='"a"')))
        opener = Opener(Response(b"two"))
        self.assertEqual(self.get(opener, cache=self.cache(refresh=True)).body, b"two")
        self.assertIsNone(opener.requests[0].get_header("If-none-match"))

    def test_offline(self):
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.get(Opener(), cache=self.cache(offline=True))
        self.get(Opener(Response(b"one")), "prices")
        self.now += 30 * DAY
        entry = self.get(Opener(), "prices", cache=self.cache(offline=True))
        self.assertEqual((entry.body, entry.stale, entry.error), (b"one", True, "offline"))

    def test_gzip(self):
        response = Response(gzip.compress(b"hello"), Content_Encoding="gzip")
        self.assertEqual(self.get(Opener(response)).body, b"hello")

    def test_retry_once_and_honour_retry_after(self):
        opener = Opener(http_error(429, Retry_After="3"), Response(b"ok"))
        self.assertEqual(self.get(opener, "prices").body, b"ok")
        self.assertEqual(self.sleeps, [3.0])
        opener = Opener(urllib.error.URLError("down"), urllib.error.URLError("down"))
        with self.assertRaisesRegex(RuntimeError, "Network error"):
            self.get(opener, "prices")
        self.assertEqual(len(opener.requests), 2)

    def test_no_retry_beyond_cap_or_on_permanent_error(self):
        for error in (http_error(429, Retry_After="3600"), http_error(404)):
            opener = Opener(error)
            with self.assertRaises(RuntimeError):
                self.get(opener, "prices")
            self.assertEqual(len(opener.requests), 1)
        self.assertEqual(self.sleeps, [])

    def test_check_rejects_body_without_storing_it(self):
        def check(body):
            if body.startswith(b"<"):
                raise ValueError("not JSON")

        self.get(Opener(Response(b"{}")), check=check)
        self.now += DAY
        entry = self.get(Opener(Response(b"<html>")), check=check)
        self.assertEqual((entry.body, entry.stale), (b"{}", True))

    def test_corrupt_body_is_ignored(self):
        self.get(Opener(Response(b"one")))
        next((self.dir / "http").glob("*.body")).write_bytes(b"tampered")
        self.assertEqual(self.get(Opener(Response(b"two"))).body, b"two")

    def test_no_keys_on_disk_or_in_errors_and_private_modes(self):
        key = {"Authorization": "Bearer SECRETTOKEN", "x-api-key": "SECRETAPIKEY"}
        self.get(Opener(Response(b"one")), headers=key)
        for path in self.dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"SECRET", path.read_bytes(), path)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        echo = http_error(400, b"bad token SECRETTOKEN SECRETAPIKEY")
        with self.assertRaises(RuntimeError) as caught:
            self.get(Opener(echo), "prices", headers=key)
        self.assertNotIn("SECRET", str(caught.exception))

    def test_unwritable_cache_does_not_fail_the_fetch(self):
        self.dir.write_bytes(b"a file where the directory should be")
        self.assertEqual(self.get(Opener(Response(b"one"))).body, b"one")

    def test_default_dir_ignores_relative_xdg(self):
        old = os.environ.get("XDG_CACHE_HOME")
        try:
            os.environ["XDG_CACHE_HOME"] = "relative"
            self.assertEqual(default_dir(), Path.home() / ".cache" / "free-model-check")
        finally:
            if old is None:
                del os.environ["XDG_CACHE_HOME"]
            else:
                os.environ["XDG_CACHE_HOME"] = old


if __name__ == "__main__":
    unittest.main()
