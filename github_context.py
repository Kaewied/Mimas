"""Fetch token-efficient GitHub pull-request context and send it to LiteLLM.

GraphQL v4 returns only the fields requested here, so a PR's description, changed
files, review threads and reviews arrive in one request instead of several REST
calls. Payload size is bounded by clipping diffs and capping list sizes before
anything reaches the model.

Usage:
    GITHUB_TOKEN=... LITELLM_API_KEY=sk-... \
    python3 github_context.py --repo owner/name --pr 42 --model my-model --dry-run
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request

GITHUB_GRAPHQL = "https://api.github.com/graphql"

QUERY = """
query($owner: String!, $name: String!, $number: Int!, $files: Int!, $threads: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      number
      title
      url
      state
      isDraft
      author { login }
      baseRefName
      headRefName
      additions
      deletions
      changedFiles
      body
      files(first: $files) {
        totalCount
        nodes { path additions deletions changeType patch }
      }
      comments(first: $threads) {
        totalCount
        nodes { author { login } body }
      }
      reviews(first: $threads) {
        totalCount
        nodes { author { login } state body }
      }
    }
  }
}
"""

SYSTEM_PROMPT = (
    "You are reviewing a pull request. Use only the provided diff, description and "
    "review threads. Be concise: list concrete issues with file paths, then a short "
    "summary. Do not invent code that is not shown."
)


def post_json(url, payload, headers, opener=urllib.request.urlopen):
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with opener(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Cannot reach {url}: {exc.reason}") from exc


def graphql(token, query, variables, opener=urllib.request.urlopen):
    result = post_json(
        GITHUB_GRAPHQL,
        {"query": query, "variables": variables},
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
         "User-Agent": "litellm-github-context"},
        opener,
    )
    if result.get("errors"):
        message = "; ".join(error.get("message", "unknown error") for error in result["errors"])
        raise RuntimeError(f"GitHub GraphQL error: {message}")
    pull = (result.get("data") or {}).get("repository", {}).get("pullRequest")
    if not pull:
        raise RuntimeError("Pull request not found or not visible to this token")
    return pull


def clip(text, limit):
    text = (text or "").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n... (truncated)"


def build_context(pull, patch_chars=1200, body_chars=4000):
    files = pull.get("files") or {}
    comments = pull.get("comments") or {}
    reviews = pull.get("reviews") or {}
    author = (pull.get("author") or {}).get("login", "unknown")
    lines = [
        f"PR #{pull['number']}: {pull['title']}",
        f"{pull['url']}",
        f"state={pull['state']} draft={pull['isDraft']} author=@{author} "
        f"{pull['baseRefName']}<-{pull['headRefName']}",
        f"+{pull['additions']} -{pull['deletions']} across {pull['changedFiles']} files",
    ]
    body = clip(pull.get("body"), body_chars)
    if body:
        lines += ["", "## Description", body]

    nodes = files.get("nodes") or []
    if nodes:
        lines += ["", f"## Files (showing {len(nodes)} of {files.get('totalCount', len(nodes))})"]
        for node in nodes:
            lines.append(
                f"### {node['path']} ({node['changeType']}, "
                f"+{node['additions']} -{node['deletions']})"
            )
            patch = clip(node.get("patch"), patch_chars)
            if patch:
                lines += ["```diff", patch, "```"]

    threads = comments.get("nodes") or []
    if threads:
        lines += ["", f"## Comments (showing {len(threads)} of {comments.get('totalCount', len(threads))})"]
        for node in threads:
            login = (node.get("author") or {}).get("login", "ghost")
            lines.append(f"- @{login}: {clip(node.get('body'), body_chars)}")

    review_nodes = reviews.get("nodes") or []
    if review_nodes:
        lines += ["", f"## Reviews (showing {len(review_nodes)} of {reviews.get('totalCount', len(review_nodes))})"]
        for node in review_nodes:
            login = (node.get("author") or {}).get("login", "ghost")
            summary = clip(node.get("body"), body_chars)
            lines.append(f"- @{login} {node['state']}: {summary}" if summary else f"- @{login} {node['state']}")
    return "\n".join(lines)


def build_messages(context):
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": context},
    ]


def review(base_url, api_key, model, context, opener=urllib.request.urlopen):
    payload = {"model": model, "messages": build_messages(context), "temperature": 0.2}
    result = post_json(
        base_url.rstrip("/") + "/v1/chat/completions",
        payload,
        {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        opener,
    )
    choices = result.get("choices") or []
    if not choices:
        raise RuntimeError(f"Unexpected LiteLLM response: {json.dumps(result)[:300]}")
    return choices[0].get("message", {}).get("content", "")


def parse_repo(value):
    parts = value.split("/")
    if len(parts) != 2 or not all(parts):
        raise argparse.ArgumentTypeError("Use the form owner/name")
    return parts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, type=parse_repo, help="owner/name")
    parser.add_argument("--pr", required=True, type=int, help="pull request number")
    parser.add_argument("--model", default=os.environ.get("LITELLM_MODEL", ""),
                        help="LiteLLM model alias (or LITELLM_MODEL)")
    parser.add_argument("--base-url", default=os.environ.get("LITELLM_BASE_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--max-files", type=int, default=20)
    parser.add_argument("--max-threads", type=int, default=10)
    parser.add_argument("--patch-chars", type=int, default=1200)
    parser.add_argument("--body-chars", type=int, default=4000)
    parser.add_argument("--dry-run", action="store_true", help="Print context without calling LiteLLM")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        parser.error("GITHUB_TOKEN is required")

    owner, name = args.repo
    try:
        pull = graphql(token, QUERY, {
            "owner": owner, "name": name, "number": args.pr,
            "files": args.max_files, "threads": args.max_threads,
        })
        context = build_context(pull, args.patch_chars, args.body_chars)
        if args.dry_run:
            print(context)
            return 0
        api_key = os.environ.get("LITELLM_API_KEY", "")
        if not api_key:
            parser.error("LITELLM_API_KEY is required unless --dry-run is set")
        if not args.model:
            parser.error("--model or LITELLM_MODEL is required unless --dry-run is set")
        print(review(args.base_url, api_key, args.model, context))
        return 0
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
