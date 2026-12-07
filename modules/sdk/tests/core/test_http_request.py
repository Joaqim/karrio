import io
import sys
import socket
import types
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

import karrio.core.utils.helpers as helpers

URL = "https://carrier.example.com/bookings"


class FakeResponse:
    def __init__(self, body: bytes = b'{"ok": true}', status: int = 200):
        self._body = body
        self.status = status
        self.headers = Message()
        self.url = URL

    def read(self):
        return self._body


class FakeSpan:
    def __init__(self, failing_keys=()):
        self.data = {}
        self.failing_keys = set(failing_keys)

    def set_data(self, key, value):
        if key in self.failing_keys:
            raise RuntimeError(f"cannot record {key}")
        self.data[key] = value


class FakeSpanContext:
    def __init__(self, span, exits):
        self.span = span
        self.exits = exits

    def __enter__(self):
        return self.span

    def __exit__(self, *exc_info):
        self.exits.append(exc_info[1])
        return False


def fake_sentry_sdk(failing_keys=(), start_span_error=None):
    module = types.ModuleType("sentry_sdk")
    module.spans = []
    module.exits = []

    def start_span(**kwargs):
        if start_span_error is not None:
            raise start_span_error
        span = FakeSpan(failing_keys)
        module.spans.append(span)
        return FakeSpanContext(span, module.exits)

    module.start_span = start_span
    return module


def http_error(code: int) -> HTTPError:
    return HTTPError(URL, code, "error", Message(), io.BytesIO(b'{"error": "x"}'))


class CountingUrlopen:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class TestHelpersUrlopenWithSpan(unittest.TestCase):
    def open(self, outcome, sentry):
        urlopen = CountingUrlopen(outcome)
        with patch.dict(sys.modules, {"sentry_sdk": sentry}), patch.object(
            helpers, "urlopen", urlopen
        ):
            try:
                result = helpers._urlopen_with_span(
                    Request(URL, data=b'{"a": 1}', method="POST"), timeout=5
                )
            except BaseException as error:
                return urlopen.calls, None, error
        return urlopen.calls, result, None

    def test_success_is_sent_once_and_traced(self):
        sentry = fake_sentry_sdk()
        calls, result, error = self.open(FakeResponse(), sentry)

        self.assertEqual(calls, 1)
        self.assertIsNone(error)
        self.assertEqual(result.read(), b'{"ok": true}')
        self.assertEqual(sentry.spans[0].data["http.status_code"], 200)
        self.assertEqual(sentry.spans[0].data["http.request.body"], '{"a": 1}')
        self.assertEqual(sentry.spans[0].data["http.response.body"], '{"ok": true}')

    def test_request_errors_are_sent_once_and_propagate_unchanged(self):
        outcomes = [
            http_error(400),
            http_error(500),
            URLError("connection refused"),
            socket.timeout("timed out"),
            TimeoutError("timed out"),
        ]

        for outcome in outcomes:
            with self.subTest(outcome=repr(outcome)):
                sentry = fake_sentry_sdk()
                calls, result, error = self.open(outcome, sentry)

                self.assertEqual(calls, 1)
                self.assertIsNone(result)
                self.assertIs(error, outcome)
                self.assertEqual(sentry.exits, [outcome])

    def test_failing_span_setup_sends_the_request_once(self):
        cases = {
            "start_span raises": fake_sentry_sdk(start_span_error=RuntimeError("no hub")),
            "request data recording raises": fake_sentry_sdk(failing_keys={"http.method"}),
            "sentry_sdk missing": None,
        }

        for name, sentry in cases.items():
            with self.subTest(name):
                calls, result, error = self.open(FakeResponse(), sentry)

                self.assertEqual(calls, 1)
                self.assertIsNone(error)
                self.assertEqual(result.read(), b'{"ok": true}')

    def test_failing_span_setup_propagates_request_errors_once(self):
        outcome = http_error(503)
        calls, result, error = self.open(
            outcome, fake_sentry_sdk(start_span_error=RuntimeError("no hub"))
        )

        self.assertEqual(calls, 1)
        self.assertIs(error, outcome)

    def test_failing_response_recording_keeps_the_response(self):
        sentry = fake_sentry_sdk(failing_keys={"http.status_code"})
        calls, result, error = self.open(FakeResponse(), sentry)

        self.assertEqual(calls, 1)
        self.assertIsNone(error)
        self.assertEqual(result.read(), b'{"ok": true}')


class TestHelpersRequestAttempts(unittest.TestCase):
    def run_request(self, outcome, max_retries=0, **kwargs):
        urlopen = CountingUrlopen(outcome)
        with patch.dict(sys.modules, {"sentry_sdk": fake_sentry_sdk()}), patch.object(
            helpers, "urlopen", urlopen
        ):
            try:
                result = helpers.request(
                    url=URL,
                    data='{"a": 1}',
                    method="POST",
                    max_retries=max_retries,
                    retry_delay=0,
                    **kwargs,
                )
            except BaseException as error:
                return urlopen.calls, None, error
        return urlopen.calls, result, None

    def test_success_is_one_attempt(self):
        calls, result, error = self.run_request(FakeResponse())

        self.assertEqual(calls, 1)
        self.assertEqual(result, '{"ok": true}')

    def test_http_errors_are_one_attempt_and_reach_on_error(self):
        for code in (400, 500):
            with self.subTest(code=code):
                outcome = http_error(code)
                seen = []
                calls, result, error = self.run_request(
                    outcome, on_error=lambda e: seen.append(e) or "handled"
                )

                self.assertEqual(calls, 1)
                self.assertEqual(result, "handled")
                self.assertEqual(seen, [outcome])

    def test_connection_errors_are_one_attempt_and_raise(self):
        for outcome in (URLError("connection refused"), socket.timeout("timed out")):
            with self.subTest(outcome=repr(outcome)):
                calls, result, error = self.run_request(outcome)

                self.assertEqual(calls, 1)
                self.assertIs(error, outcome)

    def test_retries_send_one_request_per_attempt(self):
        calls, result, error = self.run_request(
            http_error(503), max_retries=2, on_error=lambda e: "handled"
        )

        self.assertEqual(calls, 3)
        self.assertEqual(result, "handled")


if __name__ == "__main__":
    unittest.main()
