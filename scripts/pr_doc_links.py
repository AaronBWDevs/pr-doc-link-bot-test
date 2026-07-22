#!/usr/bin/env python3
"""
Generate and post/update a PR comment with links for changed Markdown files.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request


# Marker used to find and update an existing bot comment instead of duplicating.
COMMENT_MARKER = "<!-- pr-doc-links-bot -->"


def convert_file_to_url(filepath: str, branch_name: str) -> str:
    """
    Convert a changed Markdown path to a portal docs URL.

    Mapping rules:
    1. Remove leading "hana/" when present.
    2. Remove trailing ".md".
    3. Add trailing "/".
    4. Prefix with: https://dev.unify-portal.nutrien.com/branch/{branch-name}/docs/
    """
    portal_base_url = os.environ.get(
        "PORTAL_BASE_URL", "https://dev.unify-portal.nutrien.com"
    ).rstrip("/")
    cleaned_branch = urllib.parse.quote(branch_name.strip("/"), safe="")
    if not cleaned_branch:
        raise RuntimeError("pull_request.head.ref is required to build portal URLs.")

    normalized = filepath.replace("\\", "/")
    if normalized[:5].lower() == "hana/":
        normalized = normalized[len("hana/") :]
    if normalized.lower().endswith(".md"):
        normalized = normalized[: -len(".md")]
    normalized = normalized.lstrip("/")
    encoded_path = urllib.parse.quote(normalized, safe="/-._~")

    return f"{portal_base_url}/branch/{cleaned_branch}/docs/{encoded_path}/"


def github_request(method: str, url: str, token: str, payload: dict | None = None) -> dict | list:
    """Execute a GitHub API request and return decoded JSON."""
    body = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pr-doc-links-bot",
    }

    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(url=url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        response_body = response.read()
        if not response_body:
            return {}
        return json.loads(response_body.decode("utf-8"))


def parse_changed_files() -> list[str]:
    """
    Read changed markdown files from action output.

    Expected input: CHANGED_MARKDOWN_FILES_JSON from tj-actions/changed-files with json: true.
    """
    raw = os.environ.get("CHANGED_MARKDOWN_FILES_JSON", "[]").strip()
    if not raw:
        return []

    loaded: object
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        # Backward-compatible fallback for escaped JSON output such as:
        # [\"docs/a.md\",\"docs/b.md\"]
        try:
            loaded = json.loads(bytes(raw, "utf-8").decode("unicode_escape"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "CHANGED_MARKDOWN_FILES_JSON is not valid JSON. "
                "Ensure tj-actions/changed-files uses 'json: true' and 'escape_json: false'."
            ) from exc

    # Some configurations may produce a JSON string that itself contains JSON.
    if isinstance(loaded, str):
        nested = loaded.strip()
        if nested.startswith("[") or nested.startswith("{"):
            try:
                loaded = json.loads(nested)
            except json.JSONDecodeError:
                pass

    if isinstance(loaded, list):
        return [
            str(item)
            for item in loaded
            if str(item).strip() and str(item).lower().endswith(".md")
        ]
    if isinstance(loaded, str):
        raise RuntimeError(
            "CHANGED_MARKDOWN_FILES_JSON resolved to a plain string, not a JSON list."
        )
    raise RuntimeError("CHANGED_MARKDOWN_FILES_JSON must be a JSON array or string.")


def build_comment_body(markdown_files: list[str], branch_name: str) -> str:
    """Build markdown comment body shown on the PR."""
    lines = [COMMENT_MARKER, "## Documentation Links", ""]

    if not markdown_files:
        lines.append("No Markdown files were changed in this PR.")
        return "\n".join(lines)

    lines.append("Changed Markdown files and generated portal URLs:")
    lines.append("")
    for path in markdown_files:
        filename = os.path.basename(path.replace("\\", "/"))
        lines.append(f"- Markdown file: `{filename}`")
        lines.append(f"  - Source path: `{path}`")
        lines.append(f"  - Portal URL: {convert_file_to_url(path, branch_name)}")

    return "\n".join(lines)


def find_existing_comment(
    api_url: str, owner: str, repo: str, pull_number: int, token: str
) -> int | None:
    """Find an existing bot comment created by this workflow using a marker."""
    matching_bot_comment_ids: list[int] = []
    matching_any_comment_ids: list[int] = []
    page = 1

    while True:
        comments_url = (
            f"{api_url}/repos/{owner}/{repo}/issues/{pull_number}/comments"
            f"?per_page=100&page={page}"
        )
        comments = github_request("GET", comments_url, token)

        if not isinstance(comments, list):
            return None

        for comment in comments:
            body = str(comment.get("body", ""))
            author = str(comment.get("user", {}).get("login", ""))
            if COMMENT_MARKER not in body:
                continue

            comment_id = int(comment["id"])
            matching_any_comment_ids.append(comment_id)
            if author == "github-actions[bot]":
                matching_bot_comment_ids.append(comment_id)

        if len(comments) < 100:
            break
        page += 1

    if matching_bot_comment_ids:
        # Prefer updating the newest matching bot comment if duplicates exist.
        return max(matching_bot_comment_ids)
    if matching_any_comment_ids:
        return max(matching_any_comment_ids)

    return None


def post_or_update_comment(
    api_url: str, owner: str, repo: str, pull_number: int, token: str, body: str
) -> None:
    """Create a new PR comment or update the existing one."""
    existing_comment_id = find_existing_comment(api_url, owner, repo, pull_number, token)

    if existing_comment_id is None:
        url = f"{api_url}/repos/{owner}/{repo}/issues/{pull_number}/comments"
        github_request("POST", url, token, {"body": body})
        logging.info("Created new PR comment.")
        return

    url = f"{api_url}/repos/{owner}/{repo}/issues/comments/{existing_comment_id}"
    github_request("PATCH", url, token, {"body": body})
    logging.info("Updated existing PR comment (id=%s).", existing_comment_id)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    token = os.environ.get("GITHUB_TOKEN")
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    repository = os.environ.get("GITHUB_REPOSITORY")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")

    if not token:
        raise RuntimeError("GITHUB_TOKEN is required.")
    if not event_path:
        raise RuntimeError("GITHUB_EVENT_PATH is required.")
    if not repository or "/" not in repository:
        raise RuntimeError("GITHUB_REPOSITORY must be in 'owner/repo' format.")

    owner, repo = repository.split("/", 1)

    with open(event_path, "r", encoding="utf-8") as event_file:
        event = json.load(event_file)
    pull_request = event.get("pull_request")
    if not isinstance(pull_request, dict):
        raise RuntimeError("pull_request payload is missing from event data.")

    pull_number = int(pull_request["number"])
    source_branch = str(pull_request.get("head", {}).get("ref", ""))
    logging.info("PR source branch: %s", source_branch)

    markdown_files = parse_changed_files()
    markdown_files = sorted(set(markdown_files))

    logging.info("Detected %d changed Markdown file(s).", len(markdown_files))
    for item in markdown_files:
        logging.info(" - %s", item)

    comment_body = build_comment_body(markdown_files, source_branch)
    post_or_update_comment(api_url, owner, repo, pull_number, token, comment_body)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", errors="replace")
        logging.error("GitHub API error: %s - %s", exc, message)
        raise
