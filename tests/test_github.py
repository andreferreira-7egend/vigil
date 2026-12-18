"""Unit tests for the GitHub source plugin."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from vigil.config import AppConfig, open_workspace, save_secret
from vigil.http_client import HttpResponse
from vigil.sources import POLLERS, format_event_context, source_schemas
from vigil.sources.github import GitHubPoller
from vigil.store import Store


class FakeGitHubTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.return_304 = False

    def __call__(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float = 20.0,
    ) -> HttpResponse:
        del method, body, timeout
        hdrs = headers or {}
        self.calls.append((url, hdrs))

        if url.endswith("/user"):
            return _json_resp({"login": "me"})

        if "/notifications?" in url:
            if self.return_304 and "If-Modified-Since" in hdrs:
                return HttpResponse(
                    status=304,
                    headers={"last-modified": "Fri, 11 Dec 2026 10:00:00 GMT"},
                    body=b"",
                )
            return _json_resp(
                [
                    {
                        "id": "1",
                        "reason": "ci_activity",
                        "unread": True,
                        "updated_at": "2026-12-10T12:00:00Z",
                        "subject": {"type": "CheckSuite", "title": "CI failed", "url": None},
                        "repository": {"full_name": "org/repo"},
                    },
                    {
                        "id": "2",
                        "reason": "review_requested",
                        "unread": True,
                        "updated_at": "2026-12-10T11:00:00Z",
                        "subject": {
                            "type": "PullRequest",
                            "title": "feat: add widget",
                            "url": "https://api.github.com/repos/org/repo/pulls/12",
                            "latest_comment_url": "https://api.github.com/repos/org/repo/pulls/12",
                        },
                        "repository": {"full_name": "org/repo"},
                    },
                    {
                        "id": "3",
                        "reason": "comment",
                        "unread": False,
                        "updated_at": "2026-12-10T11:30:00Z",
                        "subject": {
                            "type": "PullRequest",
                            "title": "self reply",
                            "url": "https://api.github.com/repos/org/repo/pulls/13",
                            "latest_comment_url": "https://api.github.com/repos/org/repo/issues/comments/99",
                        },
                        "repository": {"full_name": "org/repo"},
                    },
                ],
                headers={"last-modified": "Fri, 11 Dec 2026 10:00:00 GMT"},
            )

        if url.endswith("/issues/comments/99"):
            return _json_resp({"id": 99, "user": {"login": "me"}, "body": "lgtm"})

        if url.endswith("/repos/org/repo/pulls/12"):
            return _json_resp(
                {
                    "html_url": "https://github.com/org/repo/pull/12",
                    "state": "open",
                    "user": {"login": "pm-bot"},
                    "body": "Generated PR body",
                    "draft": False,
                    "base": {"ref": "main"},
                    "head": {"ref": "feat/widget"},
                    "changed_files": 1,
                    "additions": 10,
                    "deletions": 2,
                    "requested_reviewers": [{"login": "me"}],
                }
            )

        if "/search/issues?" in url:
            if "review-requested" in url:
                return _json_resp(
                    {
                        "items": [
                            {
                                "number": 12,
                                "title": "feat: add widget",
                                "repository_url": "https://api.github.com/repos/org/repo",
                                "updated_at": "2026-12-10T11:00:00Z",
                                "html_url": "https://github.com/org/repo/pull/12",
                                "user": {"login": "pm-bot"},
                            }
                        ]
                    }
                )
            return _json_resp({"items": []})

        return _json_resp([])


def _json_resp(payload: Any, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        status=200,
        headers=headers or {},
        body=json.dumps(payload).encode("utf-8"),
    )


class GitHubPollerTest(unittest.TestCase):
    def test_poll_filters_hydrates_respects_304_and_formats_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp), config_path=Path(tmp) / "config.toml")
            transport = FakeGitHubTransport()
            poller = GitHubPoller(transport=transport, token_provider=lambda: "gho_test")

            with Store(cfg.db_path) as store:
                res1 = poller.poll(store, cfg)
                self.assertIsNone(res1.error)
                self.assertEqual(res1.inserted, 1)
                self.assertEqual(len(res1.events), 1)
                ev = res1.events[0]
                self.assertEqual(ev.external_id, "gh:org/repo#12:2026-12-10T11:00:00Z")
                self.assertEqual(ev.payload["head_ref"], "feat/widget")

                stored = store.list_events()[0]
                ctx = format_event_context(stored)
                self.assertIn("Source: github", ctx)
                self.assertIn("Repo: org/repo", ctx)
                self.assertIn("Generated PR body", ctx)

                transport.return_304 = True
                res2 = poller.poll(store, cfg)
                self.assertIsNone(res2.error)
                self.assertEqual(res2.inserted, 0)
                self.assertEqual(res2.fetched_raw, 1)

    def test_schema_and_workspace_token_resolution(self) -> None:
        schemas = {s["name"]: s for s in source_schemas()}
        self.assertIn("github", schemas)
        self.assertEqual(schemas["github"]["label"], "GitHub")
        setting_keys = [s["key"] for s in schemas["github"]["settings"]]
        self.assertIn("reasons", setting_keys)
        self.assertIn("subject_types", setting_keys)
        self.assertIn("github", POLLERS)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = open_workspace(Path(tmp) / "config.toml")
            with self.assertRaises(RuntimeError):
                GitHubPoller()._token(cfg)
            save_secret(cfg, "GITHUB_TOKEN", "gho_from_workspace")
            self.assertEqual(GitHubPoller()._token(cfg), "gho_from_workspace")

    def test_tail_pagination_reviews_non_pr_format_and_hydrate_event(self) -> None:
        requested_urls: list[str] = []
        extra_comments: list[dict[str, Any]] = []

        def transport(
            url: str,
            *,
            method: str = "GET",
            headers: dict[str, str] | None = None,
            body: bytes | None = None,
            timeout: float = 20.0,
        ) -> HttpResponse:
            del method, headers, body, timeout
            requested_urls.append(url)
            if url.endswith("/user"):
                return _json_resp({"login": "me"})
            if "/notifications?" in url:
                return _json_resp(
                    [
                        {
                            "id": "10",
                            "reason": "mention",
                            "unread": True,
                            "updated_at": "2026-12-10T12:00:00Z",
                            "subject": {
                                "type": "PullRequest",
                                "title": "feat: big PR",
                                "url": "https://api.github.com/repos/org/repo/pulls/77",
                                "latest_comment_url": "https://api.github.com/repos/org/repo/issues/comments/202",
                            },
                            "repository": {"full_name": "org/repo"},
                        },
                        {
                            "id": "11",
                            "reason": "mention",
                            "unread": True,
                            "updated_at": "2026-12-10T12:05:00Z",
                            "subject": {
                                "type": "Issue",
                                "title": "Bug report",
                                "url": "https://api.github.com/repos/org/repo/issues/88",
                                "latest_comment_url": "https://api.github.com/repos/org/repo/issues/88",
                            },
                            "repository": {"full_name": "org/repo"},
                        },
                    ]
                )
            if url.endswith("/issues/comments/202"):
                return _json_resp(
                    {
                        "id": 202,
                        "user": {"login": "alex"},
                        "body": "<!-- hidden -->Latest question @me",
                        "created_at": "2026-12-10T12:00:00Z",
                        "html_url": "https://github.com/org/repo/pull/77#issuecomment-202",
                    }
                )
            if url.endswith("/repos/org/repo/pulls/77"):
                return _json_resp(
                    {
                        "html_url": "https://github.com/org/repo/pull/77",
                        "state": "open",
                        "user": {"login": "maya"},
                        "body": "<!-- bot -->PR description",
                        "comments": 45,
                        "base": {"ref": "main"},
                        "head": {"ref": "feat/big"},
                        "changed_files": 2,
                        "additions": 20,
                        "deletions": 5,
                    }
                )
            if "/issues/77/comments" in url:
                return _json_resp(
                    [
                        {
                            "id": 201,
                            "user": {"login": "maya"},
                            "body": "Earlier comment on page 2",
                            "created_at": "2026-12-10T11:30:00Z",
                        },
                        {
                            "id": 202,
                            "user": {"login": "alex"},
                            "body": "<!-- hidden -->Latest question @me",
                            "created_at": "2026-12-10T12:00:00Z",
                        },
                        *extra_comments,
                    ]
                )
            if "/pulls/77/comments" in url:
                return _json_resp(
                    [
                        {
                            "id": 301,
                            "user": {"login": "reviewer"},
                            "body": "Check null guard",
                            "path": "src/app.py",
                            "line": 42,
                            "diff_hunk": "@@ -40,3 +40,4 @@",
                            "created_at": "2026-12-10T11:45:00Z",
                        }
                    ]
                )
            if "/pulls/77/reviews" in url:
                return _json_resp(
                    [
                        {
                            "id": 401,
                            "user": {"login": "lead"},
                            "state": "CHANGES_REQUESTED",
                            "body": "Needs test coverage",
                            "submitted_at": "2026-12-10T11:50:00Z",
                        }
                    ]
                )
            if url.endswith("/repos/org/repo/issues/88"):
                return _json_resp(
                    {
                        "html_url": "https://github.com/org/repo/issues/88",
                        "state": "open",
                        "user": {"login": "reporter"},
                        "body": "Issue details",
                        "comments": 0,
                    }
                )
            if "/search/issues?" in url:
                return _json_resp({"items": []})
            return _json_resp([])

        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(data_dir=Path(tmp), config_path=Path(tmp) / "config.toml")
            poller = GitHubPoller(transport=transport, token_provider=lambda: "gho_test")
            with Store(cfg.db_path) as store:
                res = poller.poll(store, cfg)
                self.assertEqual(res.inserted, 2)
                # Tail pagination fetches page=3 because PR has 45 comments (per_page=20).
                self.assertTrue(
                    any("/issues/77/comments?per_page=20&page=3" in u for u in requested_urls)
                )

                by_ref = {e.conversation_key: e for e in store.list_events()}
                pr_ev = by_ref["github:org/repo#77"]
                issue_ev = by_ref["github:org/repo#88"]

                # HTML comments are stripped and canonical history is chronological.
                self.assertEqual(pr_ev.payload["body"], "PR description")
                self.assertEqual(pr_ev.payload["latest_comment"]["body"], "Latest question @me")
                hist = pr_ev.payload["history"]
                self.assertEqual(
                    [h["kind"] for h in hist], ["issue_comment", "review_comment", "review"]
                )
                self.assertIn("src/app.py:42", hist[1]["text"])
                self.assertIn("[CHANGES_REQUESTED]", hist[2]["text"])

                # Issue formatting must NOT render PR-only Branch / Changes lines.
                issue_ctx = format_event_context(issue_ev)
                self.assertNotIn("Branch:", issue_ctx)
                self.assertNotIn("Changes:", issue_ctx)

                # Hydrating after a new comment appends it without duplicating history.
                extra_comments.append(
                    {
                        "id": 203,
                        "user": {"login": "alex"},
                        "body": "Follow-up after wait",
                        "created_at": "2026-12-10T12:15:00Z",
                    }
                )
                refreshed = poller.hydrate_event(pr_ev, cfg)
                assert refreshed is not None
                self.assertEqual(
                    [m["text"] for m in refreshed["messages"]],
                    ["Latest question @me", "Follow-up after wait"],
                )
                self.assertTrue(
                    {h["id"] for h in refreshed["history"]}.isdisjoint(
                        {m["id"] for m in refreshed["messages"]}
                    )
                )


if __name__ == "__main__":
    unittest.main()
