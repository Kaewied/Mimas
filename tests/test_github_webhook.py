import hashlib
import hmac
import json
import unittest

import github_webhook as wh


SECRET = "testsecret"


def sign(body, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def payload(action="opened", repo="Kaewied/Mimas", number=1, draft=False):
    return {
        "action": action,
        "repository": {"full_name": repo},
        "pull_request": {
            "number": number, "title": "Add feature", "html_url": "https://github.com/x/y/pull/1",
            "state": "open", "draft": draft, "user": {"login": "dev"},
            "base": {"ref": "main"}, "head": {"ref": "feat"},
            "additions": 5, "deletions": 1, "changed_files": 1, "body": "desc",
        },
    }


class Args:
    port = 8000


def settings(**overrides):
    env = {
        "GITHUB_WEBHOOK_SECRET": SECRET, "GITHUB_TOKEN": "t",
        "LITELLM_API_KEY": "k", "LITELLM_MODEL": "m",
    }
    env.update(overrides)
    return wh.Settings(env, Args())


class SignatureTests(unittest.TestCase):
    def test_valid_signature(self):
        body = b'{"a":1}'
        self.assertTrue(wh.verify_signature(SECRET, body, sign(body)))

    def test_wrong_secret_fails(self):
        body = b'{"a":1}'
        self.assertFalse(wh.verify_signature(SECRET, body, sign(body, "other")))

    def test_missing_inputs_fail(self):
        self.assertFalse(wh.verify_signature("", b"{}", "sha256=x"))
        self.assertFalse(wh.verify_signature(SECRET, b"{}", ""))
        self.assertFalse(wh.verify_signature(SECRET, b"{}", None))


class RoutingTests(unittest.TestCase):
    def test_accepts_opened_pr(self):
        ok, _ = wh.should_handle("pull_request", payload(), set())
        self.assertTrue(ok)

    def test_rejects_other_events(self):
        for event in ("push", "issues", "ping", ""):
            with self.subTest(event=event):
                ok, reason = wh.should_handle(event, payload(), set())
                self.assertFalse(ok)
                self.assertIn("event", reason)

    def test_rejects_unhandled_actions(self):
        for action in ("closed", "labeled", "edited"):
            with self.subTest(action=action):
                ok, _ = wh.should_handle("pull_request", payload(action=action), set())
                self.assertFalse(ok)

    def test_rejects_drafts(self):
        ok, reason = wh.should_handle("pull_request", payload(draft=True), set())
        self.assertFalse(ok)
        self.assertIn("draft", reason)

    def test_allowlist_filters_repos(self):
        ok, reason = wh.should_handle("pull_request", payload(repo="evil/repo"), {"Kaewied/Mimas"})
        self.assertFalse(ok)
        self.assertIn("not allowlisted", reason)
        ok, _ = wh.should_handle("pull_request", payload(repo="Kaewied/Mimas"), {"Kaewied/Mimas"})
        self.assertTrue(ok)

    def test_rejects_incomplete_payload(self):
        bad = {"action": "opened", "repository": {}, "pull_request": {"number": 1}}
        ok, reason = wh.should_handle("pull_request", bad, set())
        self.assertFalse(ok)
        self.assertIn("incomplete", reason)


class DeliveryCacheTests(unittest.TestCase):
    def test_deduplicates(self):
        cache = wh.DeliveryCache(limit=2)
        self.assertTrue(cache.first_seen("a"))
        self.assertFalse(cache.first_seen("a"))
        self.assertTrue(cache.first_seen("b"))

    def test_evicts_oldest(self):
        cache = wh.DeliveryCache(limit=2)
        cache.first_seen("a")
        cache.first_seen("b")
        cache.first_seen("c")
        self.assertTrue(cache.first_seen("a"))

    def test_missing_id_always_passes(self):
        cache = wh.DeliveryCache()
        self.assertTrue(cache.first_seen(""))
        self.assertTrue(cache.first_seen(""))


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.calls = []

    def log(self, message):
        self.logs.append(message)

    def test_invalid_signature_returns_401(self):
        body = json.dumps(payload()).encode()
        status = wh.process_delivery(settings(), "pull_request", "d1", body, "sha256=bad",
                                     log=self.log)
        self.assertEqual(status, 401)

    def test_malformed_json_returns_400(self):
        body = b"not json"
        status = wh.process_delivery(settings(), "pull_request", "d1", body, sign(body), log=self.log)
        self.assertEqual(status, 400)

    def test_ignored_event_returns_200_without_work(self):
        body = json.dumps(payload()).encode()
        status = wh.process_delivery(settings(), "ping", "d1", body, sign(body), log=self.log)
        self.assertEqual(status, 200)
        self.assertTrue(any("ignored" in m for m in self.logs))

    def test_duplicate_delivery_is_skipped(self):
        body = json.dumps(payload()).encode()
        cache = wh.DeliveryCache()
        wh.process_delivery(settings(), "ping", "same", body, sign(body), cache=cache, log=self.log)
        status = wh.process_delivery(settings(), "ping", "same", body, sign(body), cache=cache, log=self.log)
        self.assertEqual(status, 200)
        self.assertTrue(any("duplicate" in m for m in self.logs))

    def test_review_failure_returns_502(self):
        body = json.dumps(payload()).encode()

        def boom(*a, **k):
            raise RuntimeError("upstream down")

        original = wh.fetch_pull
        wh.fetch_pull = boom
        try:
            status = wh.process_delivery(settings(), "pull_request", "d1", body, sign(body),
                                         log=self.log)
        finally:
            wh.fetch_pull = original
        self.assertEqual(status, 502)
        self.assertTrue(any("review failed" in m for m in self.logs))

    def test_successful_delivery_runs_review(self):
        body = json.dumps(payload()).encode()
        original_fetch, original_review = wh.fetch_pull, wh.gh.review
        wh.fetch_pull = lambda *a, **k: {
            "number": 1, "title": "t", "url": "u", "state": "open", "isDraft": False,
            "author": {"login": "dev"}, "baseRefName": "main", "headRefName": "feat",
            "additions": 1, "deletions": 0, "changedFiles": 1, "body": "b",
            "files": {"totalCount": 0, "nodes": []},
            "comments": {"totalCount": 0, "nodes": []},
            "reviews": {"totalCount": 0, "nodes": []},
        }
        wh.gh.review = lambda *a, **k: "reviewed!"
        try:
            status = wh.process_delivery(settings(), "pull_request", "d1", body, sign(body),
                                         log=self.log)
        finally:
            wh.fetch_pull, wh.gh.review = original_fetch, original_review
        self.assertEqual(status, 200)
        self.assertTrue(any("review complete" in m for m in self.logs))


class SettingsTests(unittest.TestCase):
    def test_missing_lists_required(self):
        s = wh.Settings({}, Args())
        self.assertEqual(sorted(s.missing()), ["GITHUB_TOKEN", "GITHUB_WEBHOOK_SECRET",
                                               "LITELLM_API_KEY", "LITELLM_MODEL"])

    def test_complete_has_no_missing(self):
        self.assertEqual(settings().missing(), [])

    def test_repo_allowlist_parsing(self):
        s = settings(WEBHOOK_REPOS="a/b, c/d ,")
        self.assertEqual(s.allowed_repos, {"a/b", "c/d"})


if __name__ == "__main__":
    unittest.main()
