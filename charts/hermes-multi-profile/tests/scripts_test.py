"""Tests for files/profile-sync.py and files/team-secrets.py.

They need ruamel.yaml, which the Hermes image has. Run from the chart folder:

  docker run --rm -v "$PWD:/chart:ro" -w /chart --entrypoint /opt/hermes/.venv/bin/python \
    nousresearch/hermes-agent:v0.22.5 -m unittest discover -s tests -p '*_test.py'
"""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path

FILES = Path(__file__).resolve().parent.parent / "files"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, FILES / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync = load("profile_sync", "profile-sync.py")
team_secrets = load("team_secrets", "team-secrets.py")

SETTINGS = {
    "model": {"provider": "anthropic", "default": "claude-sonnet-5-5"},
    "secretsCommand": "team-secrets /var/run/secrets/team",
    "unrouted": "unrouted-reject",
    "unroutedProfile": "unrouted-reject",
    "path": "profiles",
    "admins": [{"user": "U0ADMIN", "dm": "D0ADMIN"}],
    "slack": {"enabled": True, "workspaceId": "T0TEAM", "allowedUsers": ["U0ADMIN", "U0ANALYST"]},
}


def new_status():
    return {"errors": [], "warnings": []}


class RepoTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def bot(self, name, routes=None, config=None):
        folder = self.root / name
        folder.mkdir(parents=True)
        (folder / "distribution.yaml").write_text(f"name: {name}\nversion: 1.0.0\n")
        if routes is not None:
            (folder / "routes.yaml").write_text(routes)
        if config is not None:
            (folder / "config.yaml").write_text(config)
        return folder


class RoutesTest(RepoTestCase):
    def test_admin_dm_bot_routes_and_catch_all_all_carry_the_workspace(self):
        bots = {"analyticsbot": self.bot("analyticsbot", 'channels: ["C0ANALYTICS"]\nusers: ["U0ANALYST"]\n'
                                         'userChannels:\n  - { user: "U0ADMIN", channel: "C0OTHER" }\n')}
        status = new_status()
        routes = sync.build_routes(bots, {"analyticsbot"}, SETTINGS, status)
        self.assertEqual(status["errors"], [])
        self.assertTrue(all(r["guild_id"] == "T0TEAM" and r["platform"] == "slack" for r in routes))
        self.assertEqual(routes[0], {"name": "botfather user_id=U0ADMIN chat_id=D0ADMIN", "platform": "slack",
                                     "guild_id": "T0TEAM", "user_id": "U0ADMIN", "chat_id": "D0ADMIN",
                                     "profile": "default"})
        scopes = [(r.get("user_id"), r.get("chat_id"), r["profile"]) for r in routes[1:]]
        self.assertEqual(scopes, [(None, "C0ANALYTICS", "analyticsbot"), ("U0ANALYST", None, "analyticsbot"),
                                  ("U0ADMIN", "C0OTHER", "analyticsbot"), (None, None, "unrouted-reject")])

    def test_the_admin_route_names_the_dm_so_it_cannot_beat_a_channel_route(self):
        routes = sync.build_routes({}, set(), SETTINGS, new_status())
        admin = routes[0]
        self.assertEqual((admin["user_id"], admin["chat_id"]), ("U0ADMIN", "D0ADMIN"))

    def test_two_bots_claiming_one_channel_refuse_the_whole_set(self):
        bots = {"a": self.bot("a", 'channels: ["C0SHARED"]\n'), "b": self.bot("b", 'channels: ["C0SHARED"]\n')}
        status = new_status()
        self.assertIsNone(sync.build_routes(bots, {"a", "b"}, SETTINGS, status))
        self.assertIn("routes: b and a both claim channel C0SHARED", status["errors"])

    def test_a_bot_cannot_claim_botfathers_dm(self):
        bots = {"a": self.bot("a", 'channels: ["D0ADMIN"]\n')}
        status = new_status()
        self.assertIsNone(sync.build_routes(bots, {"a"}, SETTINGS, status))
        self.assertIn("BotFather's DM", status["errors"][0])

    def test_unknown_keys_are_an_error_not_ignored(self):
        bots = {"a": self.bot("a", 'channel: ["C0TYPO"]\n')}
        status = new_status()
        self.assertIsNone(sync.build_routes(bots, {"a"}, SETTINGS, status))
        self.assertIn("unknown keys", status["errors"][0])

    def test_a_routed_user_outside_the_allowlist_is_a_warning(self):
        bots = {"a": self.bot("a", 'users: ["U0STRANGER"]\n')}
        status = new_status()
        self.assertIsNotNone(sync.build_routes(bots, {"a"}, SETTINGS, status))
        self.assertIn("U0STRANGER", status["warnings"][0])

    def test_a_bot_that_is_not_installed_gets_no_routes(self):
        bots = {"a": self.bot("a", 'channels: ["C0A"]\n')}
        routes = sync.build_routes(bots, set(), SETTINGS, new_status())
        self.assertNotIn("a", [r["profile"] for r in routes])

    def test_unrouted_messages_can_go_to_a_bot(self):
        settings = dict(SETTINGS, unrouted="analyticsbot")
        routes = sync.build_routes({}, {"analyticsbot"}, settings, new_status())
        self.assertEqual(routes[-1], {"name": "unrouted", "platform": "slack", "guild_id": "T0TEAM",
                                      "profile": "analyticsbot"})

    def test_no_routes_without_slack(self):
        settings = dict(SETTINGS, slack={"enabled": False, "workspaceId": "", "allowedUsers": []})
        self.assertEqual(sync.build_routes({}, set(), settings, new_status()), [])


class ConfigTest(RepoTestCase):
    def test_the_chart_owns_the_secret_source_and_defaults_the_model(self):
        folder = self.bot("a", config="agent:\n  disabled_toolsets: [terminal]\n"
                          "secrets:\n  command: {enabled: false, command: other}\n  onepassword: {enabled: true}\n")
        config = sync.patched_config(folder, SETTINGS)
        self.assertEqual(config["secrets"]["command"], {"enabled": True, "command": SETTINGS["secretsCommand"],
                                                        "override_existing": True})
        self.assertEqual(config["secrets"]["onepassword"], {"enabled": True})
        self.assertEqual(config["model"], {"provider": "anthropic", "default": "claude-sonnet-5-5"})
        self.assertEqual(config["agent"], {"disabled_toolsets": ["terminal"]})

    def test_a_bot_keeps_its_own_model(self):
        folder = self.bot("a", config="model:\n  default: claude-opus-5-5\n")
        self.assertEqual(sync.patched_config(folder, SETTINGS)["model"],
                         {"default": "claude-opus-5-5", "provider": "anthropic"})

    def test_no_config_yaml_is_fine(self):
        self.assertIn("secrets", sync.patched_config(self.bot("a"), SETTINGS))


class BotsInRepoTest(RepoTestCase):
    def test_invalid_and_reserved_names_are_refused(self):
        repo = self.root / "repo"
        for name in ("good-bot", "Bad", "default", "botfather", "unrouted-reject"):
            folder = repo / "profiles" / name
            folder.mkdir(parents=True)
            (folder / "distribution.yaml").write_text("name: x\n")
        (repo / "profiles" / "no-manifest").mkdir()
        old = sync.REPO_DIR
        sync.REPO_DIR = repo
        try:
            status = new_status()
            bots = sync.bots_in_repo(SETTINGS, status)
        finally:
            sync.REPO_DIR = old
        self.assertEqual(list(bots), ["good-bot"])
        self.assertEqual(len(status["errors"]), 4)


class NoRepositoryTest(RepoTestCase):
    def test_botfather_runs_alone_and_the_first_pass_succeeds(self):
        home = self.root / "home"
        default_config = self.root / "default-config.json"
        default_config.write_text('{"model": {"default": "claude-sonnet-5-5"}}')
        settings = dict(SETTINGS, repository="", ref="main", defaultConfigFile=str(default_config),
                        slack={"enabled": False, "workspaceId": "", "allowedUsers": []})
        saved = {k: getattr(sync, k) for k in ("HOME", "STATE_DIR", "REPO_DIR", "STAGED_DIR", "STATE_FILE", "STATUS_FILE")}
        sync.HOME, sync.STATE_DIR = home, home / ".profile-sync"
        sync.REPO_DIR, sync.STAGED_DIR = sync.STATE_DIR / "repo", sync.STATE_DIR / "staged"
        sync.STATE_FILE, sync.STATUS_FILE = sync.STATE_DIR / "state.json", sync.STATE_DIR / "status.json"
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(sync.sync_once(settings, first_pass=True))
        finally:
            for key, value in saved.items():
                setattr(sync, key, value)
        self.assertIn("profile_routes: []", (home / "config.yaml").read_text())
        self.assertIn('"errors": []', (home / ".profile-sync" / "status.json").read_text())


class TeamSecretsTest(unittest.TestCase):
    def test_prints_one_quoted_line_per_key_and_keeps_chart_keys_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            team, extra = Path(tmp, "team"), Path(tmp, "extra", "analytics-mcp-clients")
            team.mkdir()
            extra.mkdir(parents=True)
            (team / "ANTHROPIC_API_KEY").write_text("sk-test\n")
            (team / "LINEAR_API_KEY_ANALYTICSBOT").write_text("lin-test")
            (team / "SLACK_BOT_TOKEN").write_text("xoxb-test")
            (team / "BOTFATHER_GITHUB_TOKEN").write_text("ghp-test")
            (team / "MULTI_LINE_KEY").write_text("line1\nline2")
            (team / "not-a-name").write_text("x")
            (team / "..data").mkdir()
            (extra / "ANALYTICS_MCP_TOKEN_ANALYTICSBOT").write_text("mcp-test")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                team_secrets.main([str(team), str(Path(tmp, "extra"))])
        self.assertEqual(out.getvalue().splitlines(), [
            "ANTHROPIC_API_KEY='sk-test'",
            "LINEAR_API_KEY_ANALYTICSBOT='lin-test'",
            "ANALYTICS_MCP_TOKEN_ANALYTICSBOT='mcp-test'",
        ])


if __name__ == "__main__":
    unittest.main()
