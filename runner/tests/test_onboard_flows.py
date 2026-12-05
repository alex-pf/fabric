"""Offline endpoint fixtures. No credentials, subprocesses or external writes."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

from runner import onboard


class MM:
    def __init__(self):
        self.ch = None
        self.users = {"dev"}
        self.posts = {}
        self.pins = []
        self.writes = []

    def __call__(self, m, p, b=None):
        if m != "GET":
            self.writes.append((m, p))
        if (m, p) == ("GET", "users/me"):
            return {"id": "dev", "roles": "system_user"}
        if p == "teams/name/team":
            return {"id": "t"}
        if p == "teams/t/channels/name/proj":
            if self.ch is None:
                raise HTTPError("fixture", 404, "", {}, None)
            return self.ch
        if p.startswith("users/username/"):
            name = p.split("/")[-1]
            return {"id": name, "username": name, "delete_at": 0}
        if p.startswith("teams/t/members/"):
            return {"team_id": "t", "user_id": p.split("/")[-1], "delete_at": 0}
        if (m, p) == ("POST", "channels"):
            self.ch = dict(b, id="ch", delete_at=0)
            return self.ch
        if p == "channels/ch/members?page=0&per_page=100":
            return [{"user_id": uid} for uid in self.users]
        if (m, p) == ("POST", "channels/ch/members"):
            self.users.add(b["user_id"])
            return b
        if p == "channels/ch/posts?per_page=100":
            return {"order": list(self.posts), "posts": self.posts}
        if (m, p) == ("POST", "posts"):
            self.posts["post"] = dict(b, id="post", user_id="dev")
            return self.posts["post"]
        if (m, p) == ("POST", "posts/post/pin"):
            self.pins.append("post")
            return {}
        if p == "channels/ch/pinned":
            return {"order": self.pins}
        raise AssertionError((m, p, b))


class ChannelFlow(unittest.TestCase):
    def provision(self, api):
        return onboard.channel(
            api,
            "team",
            "proj",
            "client",
            "dev",
            "org/repo",
            "https://github.com/orgs/org/projects/1",
        )

    def test_create_resume_then_noop(self):
        api = MM()
        original = self.provision(api)
        self.assertEqual(api.users, {"client", "dev"})
        self.assertEqual(api.ch["type"], "P")
        self.assertEqual(api.pins, ["post"])
        api.writes.clear()
        self.assertEqual(self.provision(api), original)
        self.assertEqual(api.writes, [])
        api.pins.clear()  # partial previous run: post created, pin not committed
        self.provision(api)
        self.assertEqual(api.writes, [("POST", "posts/post/pin")])

    def test_cli_pin_readback_failure_is_not_success(self):
        api = MM()

        def dropped_pin(m, p, b=None):
            if p == "posts/post/pin":
                return {}
            return api(m, p, b)

        args = [
            "mattermost",
            "--server",
            "https://mm.example.org",
            "--team",
            "team",
            "--channel",
            "proj",
            "--repo",
            "org/repo",
            "--customer",
            "client",
            "--developer",
            "dev",
            "--board-url",
            "https://github.com/orgs/org/projects/1",
        ]
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(onboard, "API", return_value=dropped_pin) as factory,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(onboard.main(args), 1)
        factory.assert_called_once_with("https://mm.example.org/api/v4", "FABRIC_MM_TOKEN")
        self.assertFalse(out.getvalue())
        self.assertIn("закрепление", err.getvalue())

    def test_duplicates_and_outsiders_stop_without_writes(self):
        api = MM()
        self.provision(api)
        api.writes.clear()
        api.posts["other"] = api.posts["post"]
        with self.assertRaisesRegex(onboard.Blocked, "конфликт закрепления"):
            self.provision(api)
        api.users.add("outsider")
        with self.assertRaisesRegex(onboard.Blocked, "неожиданный состав"):
            self.provision(api)
        self.assertFalse(api.writes)

    def test_forbidden_lookup_is_not_create(self):
        api = MM()

        def denied(m, p, b=None):
            if "/channels/name/" in p:
                raise HTTPError("fixture", 403, "SENSITIVE", {}, None)
            return api(m, p, b)

        with self.assertRaisesRegex(onboard.Blocked, "team/proj.*HTTP 403") as error:
            self.provision(denied)
        self.assertNotIn("SENSITIVE", str(error.exception))
        self.assertFalse(api.writes)


class GitHubFlow(unittest.TestCase):
    args = (
        "github",
        "--repo",
        "org/repo",
        "--project-id",
        "PVT_x",
        "--project-owner",
        "owner",
        "--customer",
        "client",
        "--developer",
        "dev",
    )

    def setUp(self):
        self.calls = []
        self.issue = {}
        self.branch = self.head = ""
        self.note = {}
        self.deny = self.mismatch = self.admin = False

    def fixture(self, base, env):
        self.assertEqual(base, "https://api.github.com")
        who = {"FABRIC_CUSTOMER_GH_TOKEN": "client", "FABRIC_DEVELOPER_GH_TOKEN": "dev"}[env]

        def api(method, path, body=None):
            self.calls.append((who, method, path))
            if path == "user":
                return {"login": who}
            if path == "repos/org/repo":
                return {
                    "full_name": "org/repo",
                    "archived": False,
                    "has_issues": True,
                    "default_branch": "main",
                    "permissions": {"admin": self.admin and who == "dev", "push": who == "dev"},
                }
            if who == "client":
                if (method, path) == ("POST", "repos/org/repo/issues"):
                    self.issue.update(body, user={"login": who}, node_id="issue", html_url="url")
                    return {"number": 42}
                if (method, path) == ("GET", "repos/org/repo/issues/42"):
                    return self.issue.copy()
                self.fail((who, method, path))
            if path == "graphql":
                q = body["query"]
                if "viewerCanUpdate" in q:
                    return {
                        "data": {
                            "node": {
                                "id": "PVT_x",
                                "url": "project-url",
                                "closed": False,
                                "owner": {"login": "owner"},
                                "viewerCanUpdate": True,
                            }
                        }
                    }
                if "mutation" in q:
                    self.assertEqual(body["variables"], {"p": "PVT_x", "i": "issue"})
                    return {"data": {"addProjectV2ItemById": {"item": {"id": "card"}}}}
                return {"data": {"node": {"project": {"id": "PVT_x"}, "content": {"id": "issue"}}}}
            suffix = path.removeprefix("repos/org/repo/")
            if suffix == "issues/42":
                if method == "PATCH":
                    if self.deny:
                        raise HTTPError("", 403, "secret", {}, None)
                    self.issue.update(body)
                return self.issue
            if suffix == "issues/42/comments":
                self.note = dict(body, user={"login": who})
                return {"id": 5}
            if suffix == "issues/comments/5":
                return self.note
            if suffix == "commits/main":
                return {"sha": "parent", "commit": {"tree": {"sha": "tree"}}}
            if method == "PUT" and suffix.startswith("contents/"):
                self.assertEqual(body["branch"], self.branch)
                self.assertEqual(suffix, "contents/" + self.branch + ".md")
                self.head = "new"
                return {"commit": {"sha": self.head}}
            if suffix == "git/refs":
                self.branch = body["ref"].removeprefix("refs/heads/")
                self.assertTrue(self.branch.startswith("fabric-pilot-"))
                self.assertEqual(body["sha"], "parent")
                self.head = body["sha"]
                return {}
            if suffix == "git/ref/heads/" + self.branch:
                return {"object": {"sha": "wrong" if self.mismatch else self.head}}
            if suffix == "pulls":
                self.assertEqual(body["head"], self.branch)
                self.assertTrue(body["draft"])
                return {"number": 8}
            if suffix == "pulls/8":
                return {
                    "draft": True,
                    "base": {"ref": "main"},
                    "head": {"sha": "new"},
                    "user": {"login": who},
                    "html_url": "pr-url",
                }
            self.fail((method, path))

        return api

    def invoke(self, pilot=True):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(onboard, "API", self.fixture), redirect_stdout(out), redirect_stderr(err):
            code = onboard.main(list(self.args) + (["--pilot"] if pilot else []))
        return code, out.getvalue(), err.getvalue()

    def test_readonly_and_pilot_are_distinct(self):
        code, out, _ = self.invoke(False)
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(out)["live_writes_confirmed"])
        self.assertEqual([x for x in self.calls if x[1] != "GET"], [("dev", "POST", "graphql")])
        self.assertEqual(json.loads(self.invoke()[1])["result"], "pilot_verified")

    def test_admin_denial_and_mismatch(self):
        for mode, reason in [
            ("admin", "администратор"),
            ("deny", "issues/edit.*url.*org.*403"),
            ("mismatch", "contents/branch"),
        ]:
            with self.subTest(mode=mode):
                setattr(self, mode, True)
                code, out, err = self.invoke()
                self.assertEqual(code, 1)
                self.assertFalse(out)
                self.assertRegex(err, reason)
                self.assertFalse(any(p.endswith("/pulls") for _, _, p in self.calls))
                setattr(self, mode, False)
