"""Receive GitHub pull_request webhooks and trigger a LiteLLM review.

GitHub pushes events instead of being polled. Each delivery is verified with the
shared secret (X-Hub-Signature-256), de-duplicated by X-GitHub-Delivery, and only
handled for the configured repositories and PR actions. The review context is
built by github_context.build_context, so payload size stays bounded.

Local development (no public endpoint needed):
    export GITHUB_WEBHOOK_SECRET=devsecret GITHUB_TOKEN=... LITELLM_API_KEY=...
    python3 github_webhook.py --port 8000
    gh webhook forward --events=pull_request --url=http://127.0.0.1:8000/

Production: expose POST / on any HTTPS terminator and set the same secret in the
GitHub repository webhook settings.
"""
import argparse
import hashlib
import hmac
import json
import os
import sys
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import github_context as gh

HANDLED_ACTIONS = ("opened", "reopened", "synchronize")
MAX_DELIVERIES = 2000


def verify_signature(secret, body, header):
    if not secret or not header:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def parse_event(header):
    return (header or "").strip().lower()


def repo_allowed(full_name, allowed):
    return not allowed or full_name in allowed


def should_handle(event, payload, allowed_repos):
    if parse_event(event) != "pull_request":
        return False, "ignored event"
    action = payload.get("action")
    if action not in HANDLED_ACTIONS:
        return False, f"ignored action {action}"
    pull = payload.get("pull_request") or {}
    if pull.get("draft"):
        return False, "draft pull request"
    full_name = (payload.get("repository") or {}).get("full_name", "")
    if not repo_allowed(full_name, allowed_repos):
        return False, f"repository {full_name} not allowlisted"
    if not full_name or not pull.get("number"):
        return False, "incomplete payload"
    return True, "accepted"


def pull_from_payload(payload):
    pull = payload["pull_request"]
    user = pull.get("user") or {}
    base = pull.get("base") or {}
    head = pull.get("head") or {}
    return {
        "number": pull["number"], "title": pull.get("title", ""),
        "url": pull.get("html_url", ""), "state": pull.get("state", "open"),
        "isDraft": pull.get("draft", False), "author": {"login": user.get("login", "ghost")},
        "baseRefName": base.get("ref", ""), "headRefName": head.get("ref", ""),
        "additions": pull.get("additions", 0), "deletions": pull.get("deletions", 0),
        "changedFiles": pull.get("changed_files", 0), "body": pull.get("body"),
        "files": {"totalCount": 0, "nodes": []},
        "comments": {"totalCount": 0, "nodes": []},
        "reviews": {"totalCount": 0, "nodes": []},
    }


def fetch_pull(token, full_name, number, max_files, max_threads, opener=None):
    owner, name = full_name.split("/", 1)
    kwargs = {} if opener is None else {"opener": opener}
    return gh.graphql(token, gh.QUERY, {
        "owner": owner, "name": name, "number": number,
        "files": max_files, "threads": max_threads,
    }, **kwargs)


def post_comment(token, full_name, number, body, opener=None):
    url = f"https://api.github.com/repos/{full_name}/issues/{number}/comments"
    return gh.post_json(url, {"body": body}, {
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "User-Agent": "litellm-github-webhook", "Accept": "application/vnd.github+json",
    }, opener or urllib.request.urlopen)


class DeliveryCache:
    def __init__(self, limit=MAX_DELIVERIES):
        self.limit = limit
        self.seen = []
        self.index = set()

    def first_seen(self, delivery_id):
        if not delivery_id:
            return True
        if delivery_id in self.index:
            return False
        self.seen.append(delivery_id)
        self.index.add(delivery_id)
        if len(self.seen) > self.limit:
            self.index.discard(self.seen.pop(0))
        return True


class Settings:
    def __init__(self, env, args):
        self.secret = env.get("GITHUB_WEBHOOK_SECRET", "")
        self.github_token = env.get("GITHUB_TOKEN", "")
        self.litellm_key = env.get("LITELLM_API_KEY", "")
        self.base_url = env.get("LITELLM_BASE_URL", "http://127.0.0.1:8080")
        self.model = env.get("LITELLM_MODEL", "")
        self.allowed_repos = {r.strip() for r in env.get("WEBHOOK_REPOS", "").split(",") if r.strip()}
        self.post_comment = env.get("GITHUB_POST_COMMENT", "false").lower() == "true"
        self.max_files = int(env.get("WEBHOOK_MAX_FILES", "20"))
        self.max_threads = int(env.get("WEBHOOK_MAX_THREADS", "10"))
        self.patch_chars = int(env.get("WEBHOOK_PATCH_CHARS", "1200"))
        self.body_chars = int(env.get("WEBHOOK_BODY_CHARS", "4000"))
        self.port = args.port

    def missing(self):
        required = {"GITHUB_WEBHOOK_SECRET": self.secret, "GITHUB_TOKEN": self.github_token,
                    "LITELLM_API_KEY": self.litellm_key, "LITELLM_MODEL": self.model}
        return [name for name, value in required.items() if not value]


def process_delivery(settings, event, delivery_id, body, signature, cache=None,
                     opener=None, log=print):
    if not verify_signature(settings.secret, body, signature):
        log("rejected: invalid or missing signature")
        return 401
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        log("rejected: malformed JSON")
        return 400
    cache = cache or DeliveryCache()
    if not cache.first_seen(delivery_id):
        log(f"skipped: duplicate delivery {delivery_id}")
        return 200
    ok, reason = should_handle(event, payload, settings.allowed_repos)
    if not ok:
        log(f"skipped: {reason}")
        return 200
    full_name = payload["repository"]["full_name"]
    number = payload["pull_request"]["number"]
    log(f"reviewing {full_name}#{number} ({payload['action']})")
    try:
        pull = fetch_pull(settings.github_token, full_name, number,
                          settings.max_files, settings.max_threads, opener)
        context = gh.build_context(pull, settings.patch_chars, settings.body_chars)
        result = gh.review(settings.base_url, settings.litellm_key, settings.model,
                           context, opener or urllib.request.urlopen)
        log(f"review complete ({len(result)} chars)")
        if settings.post_comment:
            post_comment(settings.github_token, full_name, number, result, opener)
            log("comment posted")
        return 200
    except RuntimeError as exc:
        log(f"review failed: {exc}")
        return 502


class Handler(BaseHTTPRequestHandler):
    settings = None
    cache = DeliveryCache()

    def do_GET(self):
        if self.path.rstrip("/") == "":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "":
            self._send(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 25 * 1024 * 1024:
            self._send(413, {"error": "invalid body size"})
            return
        body = self.rfile.read(length)
        status = process_delivery(
            self.settings,
            self.headers.get("X-GitHub-Event", ""),
            self.headers.get("X-GitHub-Delivery", ""),
            body,
            self.headers.get("X-Hub-Signature-256", ""),
            self.cache,
        )
        self._send(status, {"status": "ok" if status < 400 else "error"})

    def _send(self, code, payload):
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", file=sys.stderr)


def build_server(settings, host="0.0.0.0", port=None):
    handler = type("BoundHandler", (Handler,), {"settings": settings})
    return ThreadingHTTPServer((host, port or settings.port), handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=int(os.environ.get("WEBHOOK_PORT", "8000")))
    parser.add_argument("--host", default="0.0.0.0")
    args = parser.parse_args(argv)
    settings = Settings(os.environ, args)
    missing = settings.missing()
    if missing:
        parser.error("missing required settings: " + ", ".join(missing))
    server = build_server(settings, args.host, args.port)
    repos = ", ".join(sorted(settings.allowed_repos)) or "all repositories"
    print(f"Listening on {args.host}:{args.port} for pull_request events from {repos}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("shutting down", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
