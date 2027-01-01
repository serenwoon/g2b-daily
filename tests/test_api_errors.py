"""A failed request must say why it failed, and must never say with what key.

The daily run reports connection problems through CollectionError, and that
message is the only thing a red run leaves behind. "request failed" cannot be
told apart from a DNS miss, a refused connection, or a TLS handshake that never
completed -- so the reason is carried through.

The request URL is deliberately not part of any message: it carries the service
key as a query parameter, and workflow logs are public.
"""

from __future__ import annotations

import json
import socket
import ssl
import unittest
from http.client import IncompleteRead, RemoteDisconnected
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

from g2b_daily.api import CollectionError, G2BClient


SERVICE_KEY = "super-secret-service-key"


def client(timeout: int = 30) -> G2BClient:
    return G2BClient(SERVICE_KEY, page_size=1, timeout=timeout, retry_waits=())


def failure_message(error: Exception, *, timeout: int = 30) -> str:
    """Return the CollectionError message raised when urlopen fails this way."""
    with patch("g2b_daily.api.urlopen", side_effect=error):
        try:
            client(timeout).fetch_window(
                inquiry_div="1", begin="202609010000", end="202609012359"
            )
        except CollectionError as exc:
            return str(exc)
    raise AssertionError(f"{type(error).__name__} did not raise CollectionError")


class ConnectionFailureMessageTests(unittest.TestCase):
    def test_timeout_says_it_timed_out_and_after_how_long(self) -> None:
        message = failure_message(URLError(socket.timeout()), timeout=30)
        self.assertIn("timed out", message)
        self.assertIn("30s", message)

    def test_tls_failure_names_the_handshake(self) -> None:
        message = failure_message(URLError(ssl.SSLError("WRONG_VERSION_NUMBER")))
        self.assertIn("SSLError", message)
        self.assertIn("WRONG_VERSION_NUMBER", message)

    def test_dns_failure_names_the_lookup(self) -> None:
        message = failure_message(URLError(socket.gaierror(-2, "Name or service not known")))
        self.assertIn("gaierror", message)
        self.assertIn("Name or service not known", message)

    def test_missing_reason_does_not_print_the_word_none(self) -> None:
        message = failure_message(URLError(None))
        self.assertIn("no reason given", message)
        self.assertNotIn("None", message)

    def test_string_reason_is_carried_through(self) -> None:
        self.assertIn("something odd", failure_message(URLError("something odd")))

    def test_http_error_keeps_the_status_and_gains_the_reason(self) -> None:
        error = HTTPError(
            "https://apis.data.go.kr/x", 503, "Service Unavailable", {}, None
        )
        message = failure_message(error)
        self.assertIn("503", message)
        self.assertIn("Service Unavailable", message)


class NoSecretInMessageTests(unittest.TestCase):
    """The message is the one artefact a public workflow log keeps."""

    def test_no_failure_message_carries_the_service_key(self) -> None:
        errors = [
            URLError(socket.timeout()),
            URLError(ssl.SSLError("handshake failure")),
            URLError(socket.gaierror(-2, "Name or service not known")),
            HTTPError("https://apis.data.go.kr/x", 500, "Server Error", {}, None),
            RemoteDisconnected("Remote end closed connection without response"),
            TimeoutError("The read operation timed out"),
            IncompleteRead(b"half"),
        ]
        for error in errors:
            with self.subTest(error=repr(error)):
                message = failure_message(error)
                self.assertNotIn(SERVICE_KEY, message)
                self.assertNotIn("serviceKey", message)


def reply(body: bytes) -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value.read.return_value = body
    return response


EMPTY_PAGE = json.dumps(
    {"response": {"header": {"resultCode": "00"}, "body": {"totalCount": 0}}}
).encode()


class RetryTests(unittest.TestCase):
    """A dropped connection costs a wait, not a whole day of data."""

    def run_with(self, *outcomes: object) -> tuple[object, int, list[float]]:
        """Return (items or CollectionError, requests made, waits taken)."""
        with (
            patch("g2b_daily.api.urlopen", side_effect=outcomes) as urlopen,
            patch("g2b_daily.api.time.sleep") as sleep,
            patch("g2b_daily.api.sys.stderr") as stderr,
        ):
            try:
                result: object = G2BClient(
                    SERVICE_KEY, retry_waits=(1, 2)
                ).fetch_window(
                    inquiry_div="1", begin="202609010000", end="202609012359"
                )
            except CollectionError as exc:
                result = exc
        self.assertNotIn(SERVICE_KEY, str(stderr.mock_calls))
        return result, urlopen.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_passing_failures_are_tried_again(self) -> None:
        for failure in (
            RemoteDisconnected("Remote end closed connection without response"),
            URLError(socket.timeout()),
            TimeoutError("The read operation timed out"),
            HTTPError("https://apis.data.go.kr/x", 500, "Server Error", {}, None),
            reply(b"<html>busy</html>"),
        ):
            with self.subTest(failure=repr(failure)):
                self.assertEqual(
                    self.run_with(failure, reply(EMPTY_PAGE)), ([], 2, [1])
                )

    def test_gives_up_after_the_last_wait(self) -> None:
        drops = [RemoteDisconnected("closed") for _ in range(3)]
        result, calls, waits = self.run_with(*drops)
        self.assertIsInstance(result, CollectionError)
        self.assertEqual((calls, waits), (3, [1, 2]))

    def test_a_refusal_is_not_tried_again(self) -> None:
        refusal = HTTPError("https://apis.data.go.kr/x", 403, "Forbidden", {}, None)
        result, calls, _ = self.run_with(refusal)
        self.assertIsInstance(result, CollectionError)
        self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
