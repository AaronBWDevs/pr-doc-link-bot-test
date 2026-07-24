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
# Only files under this path map to real portal documentation pages.
PORTAL_DOC_PREFIX = "hana/content/"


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


def get_changed_markdown_files(
    api_url: str, owner: str, repo: str, pull_number: int, token: str
) -> list[str]:
    """
    Retrieve changed .md files in a PR via the GitHub Pull Request Files API.

    GET /repos/{owner}/{repo}/pulls/{pull_number}/files

    Iterates all pages (up to 100 files per page) and returns only files
    that live under PORTAL_DOC_PREFIX, end with .md (case-insensitive), and
    were not deleted (status != "removed").
    """
    md_files: list[str] = []
    page = 1

    while True:
        url = (
            f"{api_url}/repos/{owner}/{repo}/pulls/{pull_number}/files"
            f"?per_page=100&page={page}"
        )
        files = github_request("GET", url, token)

        if not isinstance(files, list):
            break

        for file_entry in files:
            filename = str(file_entry.get("filename", ""))
            status = str(file_entry.get("status", ""))
            if (
                filename.lower().startswith(PORTAL_DOC_PREFIX)
                and filename.lower().endswith(".md")
                and status != "removed"
            ):
                md_files.append(filename)

        if len(files) < 100:
            break
        page += 1

    return md_files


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

    markdown_files = get_changed_markdown_files(api_url, owner, repo, pull_number, token)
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
