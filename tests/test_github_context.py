import json
import unittest

import github_context as gh


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def opener_for(payload):
    def opener(request, timeout=None):
        opener.request = request
        return FakeResponse(payload)
    return opener


def sample_pull():
    return {
        "number": 7, "title": "Add retry logic", "url": "https://github.com/o/r/pull/7",
        "state": "OPEN", "isDraft": False, "author": {"login": "dev"},
        "baseRefName": "main", "headRefName": "retry", "additions": 12,
        "deletions": 3, "changedFiles": 2, "body": "Adds retries.",
        "files": {"totalCount": 2, "nodes": [
            {"path": "app/retry.py", "additions": 10, "deletions": 2,
             "changeType": "MODIFIED", "patch": "+" + "x" * 50},
            {"path": "app/none.py", "additions": 2, "deletions": 1,
             "changeType": "ADDED", "patch": None},
        ]},
        "comments": {"totalCount": 1, "nodes": [{"author": {"login": "rev"}, "body": "nit"}]},
        "reviews": {"totalCount": 1, "nodes": [
            {"author": {"login": "rev"}, "state": "APPROVED", "body": ""}]},
    }


class ContextTests(unittest.TestCase):
    def test_clip_respects_limit(self):
        self.assertEqual(gh.clip("abcdef", 3), "abc\n... (truncated)")
        self.assertEqual(gh.clip("ab", 10), "ab")
        self.assertEqual(gh.clip(None, 10), "")

    def test_build_context_is_compact_and_complete(self):
        text = gh.build_context(sample_pull(), patch_chars=10, body_chars=100)
        self.assertIn("PR #7: Add retry logic", text)
        self.assertIn("app/retry.py", text)
        self.assertIn("... (truncated)", text)
        self.assertIn("@rev: nit", text)
        self.assertIn("@rev APPROVED", text)
        self.assertIn("showing 2 of 2", text)

    def test_build_messages_roles(self):
        messages = gh.build_messages("ctx")
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertEqual(messages[1]["content"], "ctx")

    def test_graphql_surfaces_api_errors(self):
        with self.assertRaises(RuntimeError) as ctx:
            gh.graphql("t", "q", {}, opener_for({"errors": [{"message": "Bad credentials"}]}))
        self.assertIn("Bad credentials", str(ctx.exception))

    def test_graphql_requires_pull_request(self):
        with self.assertRaises(RuntimeError):
            gh.graphql("t", "q", {}, opener_for({"data": {"repository": {"pullRequest": None}}}))

    def test_graphql_returns_pull_request(self):
        opener = opener_for({"data": {"repository": {"pullRequest": sample_pull()}}})
        self.assertEqual(gh.graphql("t", "q", {}, opener)["number"], 7)

    def test_review_extracts_content(self):
        payload = {"choices": [{"message": {"content": "Looks good"}}]}
        self.assertEqual(gh.review("http://x", "k", "m", "ctx", opener_for(payload)), "Looks good")

    def test_parse_repo_rejects_bad_input(self):
        self.assertEqual(gh.parse_repo("owner/name"), ["owner", "name"])
        for value in ("owner", "a/b/c", "/name"):
            with self.subTest(value=value), self.assertRaises(Exception):
                gh.parse_repo(value)


if __name__ == "__main__":
    unittest.main()
