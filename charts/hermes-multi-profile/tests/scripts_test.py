"""Tests for files/profile-sync.py and files/team-secrets.py.

They need ruamel.yaml, which the Hermes image has. Run from the chart folder:

  docker run --rm -v "$PWD:/chart:ro" -w /chart --entrypoint /opt/hermes/.venv/bin/python \
    nousresearch/hermes-agent:v0.22.5 -m unittest discover -s tests -p '*_test.py'
"""

import contextlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.parse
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

    def test_no_allowlist_warning_when_every_user_is_allowed(self):
        bots = {"a": self.bot("a", 'users: ["U0STRANGER"]\n')}
        settings = dict(SETTINGS, slack=dict(SETTINGS["slack"], allowAllUsers=True))
        status = new_status()
        self.assertIsNotNone(sync.build_routes(bots, {"a"}, settings, status))
        self.assertEqual(status["warnings"], [])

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


class HomeTestCase(RepoTestCase):
    """Points the sync at a temporary HERMES_HOME and records Hermes CLI calls."""

    GLOBALS = ("HOME", "STATE_DIR", "REPO_DIR", "STAGED_DIR", "STATE_FILE", "STATUS_FILE", "GIT_TOKEN_FILE", "run")

    def setUp(self):
        super().setUp()
        self.saved = {k: getattr(sync, k) for k in self.GLOBALS}
        self.home = self.root / "home"
        sync.HOME, sync.STATE_DIR = self.home, self.home / ".profile-sync"
        sync.REPO_DIR, sync.STAGED_DIR = sync.STATE_DIR / "repo", sync.STATE_DIR / "staged"
        sync.STATE_FILE, sync.STATUS_FILE = sync.STATE_DIR / "state.json", sync.STATE_DIR / "status.json"
        sync.GIT_TOKEN_FILE = self.root / "PROFILES_GIT_TOKEN"
        sync.STAGED_DIR.mkdir(parents=True)
        self.calls = []
        sync.run = self.fake_run

    def tearDown(self):
        for key, value in self.saved.items():
            setattr(sync, key, value)
        super().tearDown()

    def fake_run(self, args, **kwargs):
        self.calls.append(args[:3])
        if args[:3] == ["hermes", "profile", "install"]:
            name = args[args.index("--name") + 1]
            shutil.copytree(args[3], self.home / "profiles" / name)
            (self.home / "profiles" / name / "distribution.yaml").write_text(f"source: {args[3]}\n")
        if args[:3] == ["hermes", "profile", "delete"]:
            shutil.rmtree(self.home / "profiles" / args[3])
        return ""

    def full_status(self):
        return dict(new_status(), installed=[], updated=[], deleted=[])

    def install(self, name, soul="be helpful\n"):
        self.bot(name)
        (self.root / name / "SOUL.md").write_text(soul)
        state, status = {}, self.full_status()
        sync.apply_bots({name: self.root / name}, SETTINGS, state, status)
        self.assertEqual(status["installed"], [name])
        return state


class SafetyTest(HomeTestCase):
    def test_a_yaml_error_is_a_sync_error_not_a_crash(self):
        self.bot("brokenbot", config="model: [unclosed\n")
        with self.assertRaises(sync.SyncError):
            sync.patched_config(self.root / "brokenbot", SETTINGS)

    def test_a_missing_path_returns_none_and_deletes_nothing(self):
        sync.REPO_DIR.mkdir(parents=True)
        status = new_status()
        self.assertIsNone(sync.bots_in_repo(SETTINGS, status))
        self.assertIn("does not exist", status["errors"][0])

    def test_the_git_token_goes_only_to_an_https_repository(self):
        sync.GIT_TOKEN_FILE.write_text("secret-token\n")
        status = new_status()
        self.assertEqual(sync.git_token("https://example.org/r.git", status), "secret-token")
        self.assertIsNone(sync.git_token("http://example.org/r.git", status))
        self.assertIsNone(sync.git_token("git://example.org/r.git", status))
        self.assertEqual(len(status["warnings"]), 2)

    def test_an_empty_distribution_owned_list_stays_the_whole_payload(self):
        self.bot("allbot")
        (self.root / "allbot" / "distribution.yaml").write_text(
            "name: allbot\nversion: 1.0.0\ndistribution_owned: []\n")
        staged = sync.stage("allbot", self.root / "allbot", SETTINGS)
        self.assertIn("distribution_owned: []", (staged / "distribution.yaml").read_text())
        self.assertEqual(sync.owned_paths(staged), sync.DEFAULT_OWNED)

    def test_a_distribution_owned_list_always_gets_config_yaml(self):
        self.bot("listbot")
        (self.root / "listbot" / "distribution.yaml").write_text(
            "name: listbot\nversion: 1.0.0\ndistribution_owned: [SOUL.md]\n")
        staged = sync.stage("listbot", self.root / "listbot", SETTINGS)
        self.assertEqual(sync.owned_paths(staged), ("SOUL.md", "config.yaml"))


class OwnershipTest(HomeTestCase):
    def test_a_soul_changed_on_the_volume_is_put_back_but_a_learned_skill_stays(self):
        state = self.install("driftbot")
        installed = self.home / "profiles" / "driftbot"
        staged = sync.STAGED_DIR / "driftbot"
        self.assertFalse(sync.drifted("driftbot", staged))
        (installed / "skills" / "learned").mkdir(parents=True)
        (installed / "skills" / "learned" / "SKILL.md").write_text("made by the bot\n")
        self.assertFalse(sync.drifted("driftbot", staged))
        (installed / "SOUL.md").write_text("changed by hand\n")
        self.assertTrue(sync.drifted("driftbot", staged))
        status = self.full_status()
        sync.apply_bots({"driftbot": self.root / "driftbot"}, SETTINGS, state, status)
        self.assertEqual(status["updated"], ["driftbot"])

    def test_a_removed_bot_is_deleted_only_when_the_sync_installed_it(self):
        state = self.install("gonebot")
        status = self.full_status()
        sync.delete_bots({"gonebot"}, state, status)
        self.assertEqual(status["deleted"], ["gonebot"])
        self.assertFalse((self.home / "profiles" / "gonebot").exists())

    def test_a_profile_installed_again_from_elsewhere_is_released_not_deleted(self):
        state = self.install("takenbot")
        (self.home / "profiles" / "takenbot" / "distribution.yaml").write_text("source: /somewhere/else\n")
        status = self.full_status()
        sync.delete_bots({"takenbot"}, state, status)
        self.assertEqual(status["deleted"], [])
        self.assertTrue((self.home / "profiles" / "takenbot").is_dir())
        self.assertNotIn("takenbot", state["profiles"])
        self.assertIn("not installed by this sync", status["errors"][0])



class PassTest(HomeTestCase):
    """Whole sync passes against a local checkout, with fetch and restart replaced."""

    def setUp(self):
        super().setUp()
        self.profiles = sync.REPO_DIR / "profiles"
        (sync.REPO_DIR / ".git").mkdir(parents=True)
        self.profiles.mkdir()
        (self.profiles / "README.md").write_text("bots\n")
        default_config = self.root / "default-config.json"
        default_config.write_text("{}")
        self.settings = dict(SETTINGS, repository="https://example.org/p.git", ref="main",
                             defaultConfigFile=str(default_config))
        self.restarts_work = False
        self.saved.update(fetch=sync.fetch, restart_gateway=sync.restart_gateway, gateway_state=sync.gateway_state)
        sync.fetch = lambda settings, status: "c0ffee"
        sync.restart_gateway = self.fake_restart
        sync.gateway_state = lambda: {}

    def fake_restart(self, state, status):
        if self.restarts_work and (state.get("restart") or {}).get("pending"):
            state["restart"] = {"pending": False}

    def add(self, name, channel):
        folder = self.profiles / name
        folder.mkdir()
        (folder / "distribution.yaml").write_text(f"name: {name}\nversion: 1.0.0\n")
        (folder / "routes.yaml").write_text(f"channels: [{channel}]\n")

    def run_pass(self, first=False):
        with contextlib.redirect_stderr(io.StringIO()):
            sync.sync_once(self.settings, first_pass=first)
        return json.loads(sync.STATUS_FILE.read_text())

    def routes(self):
        return (self.home / "config.yaml").read_text()

    def start_with_config(self):
        """A first pass with a chart config, as the init container does."""
        self.default_config = Path(self.settings["defaultConfigFile"])
        self.default_config.write_text('{"model": {"default": "claude-sonnet-5-5"}, "terminal": {"timeout": 180}}')
        self.run_pass(first=True)

    def config(self):
        return sync.load_yaml(self.home / "config.yaml")

    def hermes_writes(self, change):
        config = self.config()
        change(config)
        (self.home / "config.yaml").write_text(sync.dump_yaml(config))

    def test_a_removed_bot_is_deleted_only_after_the_gateway_drops_its_routes(self):
        self.add("onebot", "C0ONE")
        self.run_pass(first=True)
        shutil.rmtree(self.profiles / "onebot")
        status = self.run_pass()
        self.assertNotIn("C0ONE", self.routes())
        self.assertEqual(status["deleted"], [])
        self.assertTrue((self.home / "profiles" / "onebot").is_dir())
        self.restarts_work = True
        status = self.run_pass()
        self.assertEqual(status["deleted"], ["onebot"])

    def test_a_missing_path_keeps_the_routes_and_the_bots(self):
        self.add("onebot", "C0ONE")
        self.run_pass(first=True)
        shutil.rmtree(self.profiles)
        status = self.run_pass()
        self.assertIn("C0ONE", self.routes())
        self.assertEqual(status["deleted"], [])
        self.assertFalse(status["restartPending"])

    def test_a_conflicting_revision_keeps_the_last_good_routes(self):
        self.add("onebot", "C0ONE")
        self.run_pass(first=True)
        self.add("otherbot", "C0ONE")
        status = self.run_pass()
        self.assertIn("both claim channel C0ONE", " ".join(status["errors"]))
        self.assertIn("profile: onebot", self.routes())
        self.assertNotIn("profile: otherbot", self.routes())
        self.assertEqual(status["deleted"], [])

    def test_clearing_the_repository_keeps_the_bots_it_installed(self):
        self.add("onebot", "C0ONE")
        self.run_pass(first=True)
        self.settings["repository"] = ""
        self.restarts_work = True
        status = self.run_pass()
        self.assertEqual(status["deleted"], [])
        self.assertTrue((self.home / "profiles" / "onebot").is_dir())
        self.assertNotIn("C0ONE", self.routes())
        self.assertIn("stay installed", status["warnings"][0])

    def test_a_setting_that_hermes_writes_stays_and_restarts_nothing(self):
        self.start_with_config()
        self.hermes_writes(lambda c: c.update(platforms={"slack": {"home_channel": {"chat_id": "D0ADMIN"}}},
                                              onboarding={"seen": {"busy_input": True}}))
        status = self.run_pass()
        self.assertEqual(self.config()["platforms"]["slack"]["home_channel"]["chat_id"], "D0ADMIN")
        self.assertTrue(self.config()["onboarding"]["seen"]["busy_input"])
        self.assertNotIn("routesChanged", status)
        self.assertFalse(status["restartPending"])

    def test_a_chart_key_that_hermes_changes_is_put_back(self):
        self.start_with_config()
        self.hermes_writes(lambda c: c["model"].update(default="another-model", provider="other"))
        status = self.run_pass()
        self.assertEqual(self.config()["model"], {"default": "claude-sonnet-5-5", "provider": "other"})
        self.assertTrue(status["restartPending"])

    def test_a_key_the_chart_no_longer_sets_is_removed(self):
        self.start_with_config()
        self.hermes_writes(lambda c: c.update(platforms={"slack": {"home_channel": {"chat_id": "D0ADMIN"}}}))
        self.default_config.write_text('{"model": {"default": "claude-sonnet-5-5"}}')
        self.run_pass()
        self.assertNotIn("terminal", self.config())
        self.assertIn("platforms", self.config())

    def test_a_new_route_is_written_and_restarts_the_gateway(self):
        self.start_with_config()
        self.add("onebot", "C0ONE")
        status = self.run_pass()
        self.assertIn("C0ONE", self.routes())
        self.assertTrue(status["restartPending"])

    def test_an_unreadable_config_is_written_again(self):
        self.start_with_config()
        (self.home / "config.yaml").write_text("model: [unclosed\n")
        self.run_pass()
        self.assertEqual(self.config()["model"]["default"], "claude-sonnet-5-5")


class FakeSlack(http.server.BaseHTTPRequestHandler):
    """conversations.open: a DM ID per known user, an error for any other."""

    dms = {"U0ADMIN": "D0ADMIN", "U0OTHER": "D0OTHER"}
    calls = []

    def do_POST(self):
        body = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        user = body["users"][0]
        FakeSlack.calls.append((self.path, self.headers["Authorization"], user))
        answer = {"ok": True, "channel": {"id": self.dms[user]}} if user in self.dms else {"ok": False, "error": "user_not_found"}
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class AdminDmTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.saved.update(SLACK_TOKEN_FILE=sync.SLACK_TOKEN_FILE, SLACK_API=sync.SLACK_API)
        self.server = http.server.HTTPServer(("127.0.0.1", 0), FakeSlack)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        sync.SLACK_API = f"http://127.0.0.1:{self.server.server_port}/api"
        sync.SLACK_TOKEN_FILE = self.root / "SLACK_BOT_TOKEN"
        sync.SLACK_TOKEN_FILE.write_text("xoxb-test\n")
        FakeSlack.calls = []

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def resolve(self, admins, state):
        status = new_status()
        with contextlib.redirect_stderr(io.StringIO()):
            return sync.resolve_admins(dict(SETTINGS, admins=admins), state, status), status

    def test_a_missing_dm_comes_from_slack_once_and_is_kept(self):
        state = {}
        admins, status = self.resolve([{"user": "U0ADMIN"}], state)
        self.assertEqual(admins, [{"user": "U0ADMIN", "dm": "D0ADMIN"}])
        self.assertEqual(FakeSlack.calls, [("/api/conversations.open", "Bearer xoxb-test", "U0ADMIN")])
        self.assertEqual(status["errors"], [])
        admins, _ = self.resolve([{"user": "U0ADMIN"}], state)
        self.assertEqual(admins, [{"user": "U0ADMIN", "dm": "D0ADMIN"}])
        self.assertEqual(len(FakeSlack.calls), 1)

    def test_a_dm_in_the_values_needs_no_call(self):
        admins, _ = self.resolve([{"user": "U0ADMIN", "dm": "D0GIVEN"}], {})
        self.assertEqual(admins, [{"user": "U0ADMIN", "dm": "D0GIVEN"}])
        self.assertEqual(FakeSlack.calls, [])

    def test_an_admin_without_a_dm_gets_no_route_and_the_others_keep_theirs(self):
        state = {}
        admins, status = self.resolve([{"user": "U0GONE"}, {"user": "U0OTHER"}], state)
        self.assertEqual(admins, [{"user": "U0OTHER", "dm": "D0OTHER"}])
        self.assertIn("no DM for U0GONE yet, retrying: conversations.open: user_not_found", status["errors"][0])
        self.assertNotIn("U0GONE", state["adminDms"])
        routes = sync.build_routes({}, set(), dict(SETTINGS, admins=admins), new_status())
        self.assertNotIn("U0GONE", json.dumps(routes))

    def test_no_token_is_an_error_not_a_crash(self):
        sync.SLACK_TOKEN_FILE.unlink()
        admins, status = self.resolve([{"user": "U0ADMIN"}], {})
        self.assertEqual(admins, [])
        self.assertIn("SLACK_BOT_TOKEN is not in the team's Secret", status["errors"][0])

    def test_no_slack_no_admins(self):
        settings = dict(SETTINGS, admins=[{"user": "U0ADMIN"}], slack=dict(SETTINGS["slack"], enabled=False))
        self.assertEqual(sync.resolve_admins(settings, {}, new_status()), [])
        self.assertEqual(FakeSlack.calls, [])


class RestartTest(HomeTestCase):
    def setUp(self):
        super().setUp()
        self.home.mkdir(exist_ok=True)

    def gateway(self, pid, running="running"):
        (self.home / "gateway_state.json").write_text(json.dumps({"pid": pid, "gateway_state": running}))

    def test_a_failed_request_stays_pending_and_is_reported(self):
        self.gateway(100)
        state, status = {"restart": {"pending": True}}, new_status()
        sync.restart_gateway(state, status)
        self.assertTrue(state["restart"]["pending"])
        self.assertNotIn("oldPid", state["restart"])
        self.assertIn("retrying", status["errors"][0])

    def test_pending_until_a_new_gateway_process_runs(self):
        state, status = {"restart": {"pending": True, "oldPid": 100}}, new_status()
        self.gateway(100)
        sync.restart_gateway(state, status)
        self.assertTrue(state["restart"]["pending"])
        self.gateway(200, running="starting")
        sync.restart_gateway(state, status)
        self.assertTrue(state["restart"]["pending"])
        self.gateway(200)
        sync.restart_gateway(state, status)
        self.assertFalse(state["restart"]["pending"])
        self.assertEqual(status["errors"], [])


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
