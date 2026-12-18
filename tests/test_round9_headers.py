"""Secret-bearing header values in the wrapped command are redacted."""

import unittest

import _isolate  # noqa: F401  (isolate ~/.shortleash before importing)

from shortleash import receipt as receipt_mod

r = receipt_mod.redact_argv


class TestHeaderRedaction(unittest.TestCase):
    def test_header_pairs(self):
        self.assertEqual(
            r(["curl", "-H", "x-api-key: abc123", "https://x.test"]),
            ["curl", "-H", "x-api-key: ***", "https://x.test"],
        )
        self.assertEqual(
            r(["curl", "--header", "Authorization: Bearer abc123"]),
            ["curl", "--header", "Authorization: ***"],
        )
        self.assertEqual(
            r(["curl", "-H", "Cookie: sid=abc"]), ["curl", "-H", "Cookie: ***"]
        )
        self.assertEqual(
            r(["curl", "-H", "X-Auth-Token:abc"]), ["curl", "-H", "X-Auth-Token: ***"]
        )

    def test_glued_and_equals_forms(self):
        self.assertEqual(r(["curl", "-Hx-api-key: abc"]), ["curl", "-Hx-api-key: ***"])
        self.assertEqual(
            r(["curl", "--header=Authorization: Basic Zm9v"]),
            ["curl", "--header=Authorization: ***"],
        )

    def test_curl_user_and_cookie_flags(self):
        self.assertEqual(
            r(["curl", "-u", "bob:hunter2", "x"]), ["curl", "-u", "***", "x"]
        )
        # 0.2.0 (feat/r10) redacts the whole user:password, user name included.
        self.assertEqual(r(["curl", "--user=bob:hunter2"]), ["curl", "--user=***"])
        self.assertEqual(
            r(["curl", "--oauth2-bearer", "abc"]), ["curl", "--oauth2-bearer", "***"]
        )
        self.assertEqual(r(["curl", "-b", "sid=abc"]), ["curl", "-b", "***"])

    def test_non_secret_headers_and_args_untouched(self):
        argv = [
            "curl",
            "-H",
            "Content-Type: application/json",
            "-H",
            "Accept: */*",
            "https://x.test:8080/a",
            "--set",
            "mode:fast",
        ]
        self.assertEqual(r(argv), argv)
        argv = ["claude", "-p", "say hi: there", "--model", "opus"]
        self.assertEqual(r(argv), argv)

    def test_original_not_mutated(self):
        argv = ["curl", "-H", "x-api-key: abc"]
        r(argv)
        self.assertEqual(argv, ["curl", "-H", "x-api-key: abc"])


if __name__ == "__main__":
    unittest.main()
