"""Sync the team's bots from the profiles repository into Hermes.

Runs once in the `sync` init container, then every `profiles.syncInterval` seconds in the
`profile-sync` container. One pass:

1. Fetch the repository at the configured ref.
2. For each folder under the configured path with a distribution.yaml: stage a copy with
   the chart's settings added to its config.yaml, then `hermes profile install` it (new)
   or `hermes profile update --force-config` it (changed). Git wins for every file the
   distribution owns.
3. `hermes profile delete` every bot this sync installed that the repository no longer
   has. Profiles made by hand are never touched.
4. Put into the default profile's config.yaml the chart's BotFather config plus
   `gateway.profile_routes`, built from the admins (with the DM IDs that Slack gives
   for them), every bot's routes.yaml and the catch-all route. Every other key of the
   file stays: Hermes writes its own settings there at runtime (a home channel, a seen
   hint). The gateway reads its routes only when it starts, so when the sync changes
   the file, it asks the gateway to restart over its control socket (`pause-for-update`):
   it finishes running turns (agent.restart_drain_timeout), exits, and its supervisor
   starts it again.

It writes what it did to /opt/data/.profile-sync/status.json, which BotFather reads.
"""

import argparse
import base64
import copy
import datetime
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
STATE_DIR = HOME / ".profile-sync"
REPO_DIR = STATE_DIR / "repo"
STAGED_DIR = STATE_DIR / "staged"
STATE_FILE = STATE_DIR / "state.json"
STATUS_FILE = STATE_DIR / "status.json"
SETTINGS_FILE = Path(os.environ.get("PROFILE_SYNC_SETTINGS", "/config/profile-sync.json"))
GIT_TOKEN_FILE = Path(os.environ.get("PROFILES_GIT_TOKEN_FILE", "/var/run/secrets/team/PROFILES_GIT_TOKEN"))
SLACK_TOKEN_FILE = Path(os.environ.get("SLACK_BOT_TOKEN_FILE", "/var/run/secrets/team/SLACK_BOT_TOKEN"))
SLACK_API = os.environ.get("SLACK_API", "https://slack.com/api")

# Hermes' own rule for a profile name, plus the names this chart reserves.
PROFILE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_NAMES = {"default", "botfather"}
# What a distribution owns when its manifest names nothing (Hermes' DEFAULT_DIST_OWNED).
# cron/ and distribution.yaml are left out of the drift check: Hermes merges the first
# and writes the install source into the second.
DEFAULT_OWNED = ("SOUL.md", "config.yaml", "mcp.json", "skills")

yaml = YAML(typ="safe", pure=True)
yaml.default_flow_style = False


class SyncError(Exception):
    pass


def log(message):
    print(f"[profile-sync] {message}", file=sys.stderr, flush=True)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_yaml(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return yaml.load(handle)
    except YAMLError as exc:
        raise SyncError(f"{Path(path).name} is not valid YAML: {exc}".replace("\n", " ")) from exc


def dump_yaml(data):
    from io import StringIO

    out = StringIO()
    yaml.dump(data, out)
    return out.getvalue()


def write_if_changed(path, text):
    path = Path(path)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp, path)
    return True


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def run(args, **kwargs):
    # Never put a credential in args: they are logged.
    log("$ " + " ".join(args))
    proc = subprocess.run(args, capture_output=True, text=True, timeout=600, **kwargs)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise SyncError(f"{args[0]} {args[1] if len(args) > 1 else ''} failed: " + " | ".join(detail))
    return proc.stdout


# --- 1. git ------------------------------------------------------------------------


def git_token(repository, status):
    """The read token for the profiles repository, only for an https:// URL: over any
    other transport the header would travel in clear text, or nowhere useful."""
    if not GIT_TOKEN_FILE.is_file():
        return None
    token = GIT_TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        return None
    if not repository.startswith("https://"):
        status["warnings"].append("PROFILES_GIT_TOKEN is set, but the repository URL is not https://; not sent")
        return None
    return token


def git(*args, token=None):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    if token:
        # Through the environment, not `-c`: the command line is logged.
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    return run(["git", "-C", str(REPO_DIR), *args], env=env)


def fetch(settings, status):
    REPO_DIR.mkdir(parents=True, exist_ok=True)
    if not (REPO_DIR / ".git").exists():
        git("init", "--quiet")
    remotes = git("remote").split()
    git("remote", "set-url" if "origin" in remotes else "add", "origin", settings["repository"])
    git("fetch", "--quiet", "--depth", "1", "origin", settings["ref"], token=git_token(settings["repository"], status))
    git("checkout", "--quiet", "--force", "FETCH_HEAD")
    git("clean", "--quiet", "-fdx")
    return git("rev-parse", "HEAD").strip()


# --- 2. stage, install, update -------------------------------------------------------


def bots_in_repo(settings, status):
    """The bots in the checkout, or None when the folder is missing. A missing folder is
    a wrong path or a move, not a request to delete every bot."""
    root = REPO_DIR / settings["path"]
    bots = {}
    if not root.is_dir():
        status["errors"].append(f"{settings['path']}/ does not exist in the repository; no bot or route changed "
                                "(to remove the last bot, keep another file in the folder)")
        return None
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if not (folder / "distribution.yaml").is_file():
            continue
        name = folder.name
        if not PROFILE_NAME.match(name):
            status["errors"].append(f"{name}: not a valid profile name (a lowercase letter or digit, "
                                    "then lowercase letters, digits, - and _; at most 64)")
            continue
        if name in RESERVED_NAMES or name == settings["unroutedProfile"]:
            status["errors"].append(f"{name}: the name is reserved by the chart")
            continue
        bots[name] = folder
    return bots


def patched_config(folder, settings):
    """The bot's config.yaml with the chart's settings added. The chart owns the secret
    source: every bot reads the team's Secrets the same way. The model is a default."""
    path = folder / "config.yaml"
    config = load_yaml(path) if path.is_file() else {}
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise SyncError("config.yaml is not a mapping")
    secrets = config.get("secrets")
    if not isinstance(secrets, dict):
        secrets = config["secrets"] = {}
    secrets["command"] = {"enabled": True, "command": settings["secretsCommand"], "override_existing": True}
    model = config.get("model")
    if model is None:
        config["model"] = dict(settings["model"])
    elif isinstance(model, dict):
        for key, value in settings["model"].items():
            model.setdefault(key, value)
    return config


def owned_paths(staged):
    """What the distribution owns: its manifest's distribution_owned list, or Hermes'
    default."""
    manifest = load_yaml(staged / "distribution.yaml") or {}
    owned = manifest.get("distribution_owned") if isinstance(manifest, dict) else None
    if not isinstance(owned, list) or not owned:
        # Hermes reads a missing or empty list as the whole payload.
        return DEFAULT_OWNED
    return tuple(str(p).strip("/") for p in owned if str(p).strip("/"))


def stage(name, folder, settings):
    target = STAGED_DIR / name
    tmp = STAGED_DIR / f".{name}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(folder, tmp, symlinks=True)
    (tmp / "config.yaml").write_text(dump_yaml(patched_config(folder, settings)), encoding="utf-8")
    manifest = load_yaml(tmp / "distribution.yaml") or {}
    if not isinstance(manifest, dict):
        raise SyncError("distribution.yaml is not a mapping")
    owned = manifest.get("distribution_owned")
    if isinstance(owned, list) and owned and "config.yaml" not in owned:
        # The bot must install the chart's config.yaml: it carries the secret source.
        manifest["distribution_owned"] = owned + ["config.yaml"]
        (tmp / "distribution.yaml").write_text(dump_yaml(manifest), encoding="utf-8")
    shutil.rmtree(target, ignore_errors=True)
    os.replace(tmp, target)
    return target


def drifted(name, staged):
    """True when an installed file that the distribution owns differs from git, for
    example a SOUL.md changed on the volume. Files the distribution does not ship, such
    as a skill the bot made itself, memory and sessions, are not compared."""
    home = HOME / "profiles" / name
    for owned in owned_paths(staged):
        if owned == "distribution.yaml" or owned.split("/")[0] == "cron":
            continue
        source = staged / owned
        files = [source] if source.is_file() else sorted(p for p in source.rglob("*") if p.is_file()) if source.is_dir() else []
        for path in files:
            rel = path.relative_to(staged)
            if rel.parts[0] == "skills" and len(rel.parts) > 1 and rel.parts[1].startswith("."):
                continue
            installed = home / rel
            if not installed.is_file() or installed.read_bytes() != path.read_bytes():
                return True
    return False


def digest(folder):
    hasher = hashlib.sha256()
    for path in sorted(p for p in Path(folder).rglob("*") if p.is_file()):
        hasher.update(str(path.relative_to(folder)).encode())
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def installed_source(name):
    manifest = HOME / "profiles" / name / "distribution.yaml"
    if not manifest.is_file():
        return None
    data = load_yaml(manifest) or {}
    return data.get("source") if isinstance(data, dict) else None


def ours(name):
    """True when the profile on disk is the one this sync installed: its recorded source
    is our staged folder. A profile someone made by hand under the same name is not."""
    try:
        return installed_source(name) == str(STAGED_DIR / name)
    except SyncError:
        return False


def release(name, managed, status):
    """Stop managing a profile that is no longer ours, and touch nothing of it."""
    managed.pop(name, None)
    status["errors"].append(f"{name}: the profile on disk was not installed by this sync; "
                            "left alone and no longer managed")


def apply_bots(bots, settings, state, status):
    """Install and update. Deletion is a separate step: see delete_bots."""
    managed = state.setdefault("profiles", {})
    for name, folder in bots.items():
        try:
            exists = (HOME / "profiles" / name).is_dir()
            if exists and not ours(name):
                if name in managed:
                    release(name, managed, status)
                    continue
                raise SyncError("a profile with this name exists and was not installed by this sync")
            staged = stage(name, folder, settings)
            new_hash = digest(staged)
            if not exists:
                run(["hermes", "profile", "install", str(staged), "--name", name, "--yes"])
                status["installed"].append(name)
            elif managed.get(name) != new_hash or drifted(name, staged):
                run(["hermes", "profile", "update", name, "--force-config", "--yes"])
                status["updated"].append(name)
            managed[name] = new_hash
        except (SyncError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            status["errors"].append(f"{name}: {exc}")


def delete_bots(names, state, status):
    """Delete bots that the repository no longer has. Call it only when the running
    gateway no longer routes to them: a delete removes memory and sessions for good."""
    managed = state.setdefault("profiles", {})
    for name in sorted(names):
        try:
            if (HOME / "profiles" / name).is_dir() and not ours(name):
                release(name, managed, status)
                continue
            if (HOME / "profiles" / name).is_dir():
                try:
                    run(["hermes", "profile", "delete", name, "--yes"])
                except SyncError as exc:
                    # Hermes can exit non-zero after it deleted the profile, when a cleanup
                    # step after the delete fails. The profile is gone; record that.
                    if (HOME / "profiles" / name).is_dir():
                        raise
                    status["warnings"].append(f"{name}: deleted, with a warning: {exc}")
            shutil.rmtree(STAGED_DIR / name, ignore_errors=True)
            del managed[name]
            status["deleted"].append(name)
        except (SyncError, OSError, subprocess.TimeoutExpired) as exc:
            status["errors"].append(f"{name}: delete failed: {exc}")


# --- 4. routes -----------------------------------------------------------------------


def as_ids(value, what):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, (str, int)) and str(v).strip() for v in value):
        raise SyncError(f"routes.yaml: {what} must be a list of IDs")
    return [str(v).strip() for v in value]


def bot_routes(name, folder):
    path = folder / "routes.yaml"
    if not path.is_file():
        return []
    data = load_yaml(path) or {}
    if not isinstance(data, dict):
        raise SyncError("routes.yaml is not a mapping")
    unknown = set(data) - {"channels", "users", "userChannels"}
    if unknown:
        raise SyncError(f"routes.yaml: unknown keys {sorted(unknown)}")
    routes = [{"chat_id": c} for c in as_ids(data.get("channels"), "channels")]
    routes += [{"user_id": u} for u in as_ids(data.get("users"), "users")]
    pairs = data.get("userChannels") or []
    if not isinstance(pairs, list):
        raise SyncError("routes.yaml: userChannels must be a list")
    for pair in pairs:
        if not isinstance(pair, dict) or not pair.get("user") or not pair.get("channel"):
            raise SyncError("routes.yaml: each userChannels entry needs user and channel")
        routes.append({"user_id": str(pair["user"]), "chat_id": str(pair["channel"])})
    for route in routes:
        route["profile"] = name
    return routes


def build_routes(bots, served, settings, status):
    """Every Slack route, or None when the set is inconsistent. Routes from the
    repository may not reach the default profile, and no two may claim one scope."""
    slack = settings["slack"]
    if not slack["enabled"]:
        return []
    workspace = slack["workspaceId"]
    allowed = set(slack["allowedUsers"])
    routes, claimed, ok = [], {}, True

    def add(route, owner):
        nonlocal ok
        scope = (route.get("user_id"), route.get("chat_id"))
        if scope in claimed:
            what = " in ".join(f"{k} {v}" for k, v in zip(("user", "channel"), scope) if v)
            status["errors"].append(f"routes: {owner} and {claimed[scope]} both claim {what}")
            ok = False
            return
        claimed[scope] = owner
        user = route.get("user_id")
        if user and user not in allowed and not slack.get("allowAllUsers"):
            status["warnings"].append(f"routes: {owner} routes {user}, who is not in slack.allowedUsers")
        parts = [owner] + [f"{k}={route[k]}" for k in ("user_id", "chat_id") if route.get(k)]
        routes.append({"name": " ".join(parts), "platform": "slack", "guild_id": workspace, **route})

    for admin in settings["admins"]:
        add({"user_id": admin["user"], "chat_id": admin["dm"], "profile": "default"}, "botfather")
    admin_dms = {admin["dm"] for admin in settings["admins"]}
    for name in sorted(bots):
        if name not in served:
            continue
        try:
            for route in bot_routes(name, bots[name]):
                if route.get("chat_id") in admin_dms:
                    raise SyncError(f"routes.yaml claims BotFather's DM {route['chat_id']}")
                add(route, name)
        except (SyncError, OSError, ValueError) as exc:
            status["errors"].append(f"{name}: {exc}")
            ok = False
    target = settings["unrouted"]
    if target != settings["unroutedProfile"] and target not in served:
        status["warnings"].append(f"botFather.unrouted names {target}, which is not installed; Hermes rejects those messages")
    routes.append({"name": "unrouted", "platform": "slack", "guild_id": workspace, "profile": target})
    return routes if ok else None


def merge_over(base, over):
    """Put every leaf of `over` into `base`. Other keys of `base` stay."""
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge_over(base[key], value)
        else:
            base[key] = copy.deepcopy(value)


def drop_removed(base, before, after):
    """Remove from `base` the keys that `before` set and `after` no longer sets."""
    for key, value in before.items():
        if key not in after:
            base.pop(key, None)
        elif isinstance(value, dict) and isinstance(after[key], dict) and isinstance(base.get(key), dict):
            drop_removed(base[key], value, after[key])


def write_default_config(settings, routes, state):
    """Put the chart's BotFather config and the routes into the default profile's
    config.yaml. Hermes writes its own settings to this file at runtime (a home channel,
    a seen hint), so every other key stays. Returns True when the file changed."""
    chart = read_json(settings["defaultConfigFile"], None)
    if chart is None:
        raise SyncError(f"cannot read {settings['defaultConfigFile']}")
    chart.setdefault("gateway", {})["profile_routes"] = routes
    path = HOME / "config.yaml"
    current = {}
    if path.exists():
        try:
            current = load_yaml(path) or {}
        except SyncError as exc:
            log(f"warning {exc}; writing it again")
        if not isinstance(current, dict):
            current = {}
    config = copy.deepcopy(current)
    drop_removed(config, state.get("defaultConfig") or {}, chart)
    merge_over(config, chart)
    state["defaultConfig"] = chart
    if path.exists() and config == current:
        return False
    return write_if_changed(path, dump_yaml(config))


def gateway_state():
    return read_json(HOME / "gateway_state.json", {})


def restart_gateway(state, status):
    """Make the running gateway load the routes on disk. Hermes reads them only when it
    starts. The restart stays pending in the state file until a new gateway process
    runs: the socket accepting the request is not proof that the routes are loaded."""
    restart = state.get("restart") or {}
    if not restart.get("pending"):
        return
    running = gateway_state()
    old_pid = restart.get("oldPid")
    if old_pid is not None:
        if running.get("pid") not in (None, old_pid) and running.get("gateway_state") == "running":
            state["restart"] = {"pending": False}
            log(f"the gateway restarted (pid {old_pid} -> {running.get('pid')}) and loaded the routes")
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(10)
            conn.connect(str(HOME / "gateway.sock"))
            conn.sendall(json.dumps({"verb": "pause-for-update", "id": 1}).encode() + b"\n")
            answer = json.loads(conn.makefile().readline() or "{}")
        if not answer.get("ok"):
            raise SyncError(answer.get("error", "no answer"))
        result = answer.get("result") or {}
        restart["oldPid"] = result.get("pid") or running.get("pid")
        state["restart"] = restart
        log(f"asked the gateway to restart for the new routes: {result}")
    except (OSError, ValueError, SyncError) as exc:
        status["errors"].append(f"the routes changed, but the gateway restart failed; retrying: {exc}")


# --- admins ---------------------------------------------------------------------------


def open_dm(user, token):
    """The ID of the direct message between the app and a user. conversations.open
    returns the DM that exists, or opens one; it sends no message."""
    request = urllib.request.Request(
        f"{SLACK_API}/conversations.open", data=urllib.parse.urlencode({"users": user}).encode(),
        headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            answer = json.loads(response.read() or b"{}")
    except (OSError, ValueError) as exc:
        raise SyncError(f"conversations.open: {exc}") from exc
    channel = (answer.get("channel") or {}).get("id") if answer.get("ok") else None
    if not channel:
        raise SyncError(f"conversations.open: {answer.get('error', 'no channel in the answer')}")
    return channel


def resolve_admins(settings, state, status):
    """The admins, each with the ID of their DM with the app. An admin without `dm` in
    the values gets it from Slack once; the state file keeps it. An admin whose DM is
    not known yet gets no route in this pass, so their messages are rejected, never
    routed to a bot."""
    if not settings["slack"]["enabled"]:
        return []
    known = state.setdefault("adminDms", {})
    token = None
    admins = []
    for admin in settings["admins"]:
        user, dm = admin["user"], admin.get("dm") or known.get(admin["user"])
        if not dm:
            try:
                if token is None:
                    token = SLACK_TOKEN_FILE.read_text(encoding="utf-8").strip() if SLACK_TOKEN_FILE.is_file() else ""
                if not token:
                    raise SyncError("SLACK_BOT_TOKEN is not in the team's Secret")
                dm = known[user] = open_dm(user, token)
                log(f"the DM of admin {user} is {dm}")
            except SyncError as exc:
                status["errors"].append(f"botFather.admins: no DM for {user} yet, retrying: {exc}")
                continue
        admins.append({"user": user, "dm": dm})
    return admins


# --- one pass ------------------------------------------------------------------------


def sync_once(settings, first_pass):
    STAGED_DIR.mkdir(parents=True, exist_ok=True)
    state = read_json(STATE_FILE, {})
    status = {"time": now(), "repository": settings["repository"], "ref": settings["ref"],
              "commit": None, "installed": [], "updated": [], "deleted": [], "errors": [], "warnings": []}
    settings = dict(settings, admins=resolve_admins(settings, state, status))
    if not settings["repository"]:
        # No profiles repository: BotFather alone, with no bot routes. Bots that an
        # earlier repository installed stay, with their memory: clearing the setting
        # must not delete them. Remove them from git first to delete them.
        bots, fetched = {}, False
        shutil.rmtree(REPO_DIR, ignore_errors=True)
        if state.get("profiles"):
            status["warnings"].append("no profiles repository; bots installed before stay installed, without routes: "
                                      + ", ".join(sorted(state["profiles"])))
    else:
        fetched = False
        try:
            status["commit"] = state["commit"] = fetch(settings, status)
            fetched = True
        except (SyncError, OSError, subprocess.TimeoutExpired) as exc:
            status["errors"].append(f"fetch: {exc}")
        # After a failed fetch, the last checkout still gives the routes.
        bots = bots_in_repo(settings, status) if (REPO_DIR / ".git").exists() else {}

    # The new revision is applied only when its routes are consistent as a whole.
    # Otherwise, and when the path is missing, the last good routes stay and no bot is
    # deleted: one bad revision must not redirect Slack traffic or remove a bot.
    consistent = bots is not None and build_routes(bots, set(bots), settings, status) is not None
    if fetched and bots is not None:
        apply_bots(bots, settings, state, status)
    served = set(state.get("profiles", {}))
    removed = served - set(bots) if fetched and consistent else set()

    if consistent:
        # Routes of the new revision, without the bots that go.
        routes = build_routes(bots, served & set(bots), settings, {"errors": [], "warnings": []})
    else:
        routes = None
    if routes is None:
        routes = state.get("routes")
        if routes is None:
            routes = build_routes({}, set(), settings, {"errors": [], "warnings": []})
        status["errors"].append("routes: kept the last good route set")
    else:
        state["routes"] = routes
    if write_default_config(settings, routes, state):
        status["routesChanged"] = True
        log(f"wrote {HOME / 'config.yaml'} with {len(routes)} routes")
        state["restart"] = {"pending": not first_pass}
    if first_pass:
        # The gateway starts after this pass and reads the routes then.
        state["restart"] = {"pending": False}
    else:
        restart_gateway(state, status)
    if removed and not (state.get("restart") or {}).get("pending"):
        # The routes on disk and in the gateway no longer name these bots.
        delete_bots(removed, state, status)
    elif removed:
        status["warnings"].append("deleted after the gateway restarts: " + ", ".join(sorted(removed)))
    served = set(state.get("profiles", {}))
    status["restartPending"] = bool((state.get("restart") or {}).get("pending"))
    status["active"] = sorted(served & set(gateway_state().get("served_profiles") or []))

    status["profiles"] = sorted(served)
    write_if_changed(STATE_FILE, json.dumps(state, indent=2, sort_keys=True) + "\n")
    write_if_changed(STATUS_FILE, json.dumps(status, indent=2) + "\n")
    for error in status["errors"]:
        log(f"ERROR {error}")
    for warning in status["warnings"]:
        log(f"warning {warning}")
    log(f"commit={status['commit']} installed={status['installed']} updated={status['updated']} "
        f"deleted={status['deleted']} serving={status['profiles']}")
    # The first pass fails the pod only when the repository was never fetched: a wrong
    # URL or ref then shows at deploy time instead of as a silent empty team.
    if first_pass and settings["repository"] and not state.get("commit"):
        return False
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true", help="sync every profiles.syncInterval seconds")
    args = parser.parse_args()
    settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    if not args.loop:
        return 0 if sync_once(settings, first_pass=True) else 1
    interval = int(settings["interval"])
    while True:
        time.sleep(interval)
        try:
            sync_once(settings, first_pass=False)
        except Exception as exc:  # keep the loop alive; the next pass retries
            log(f"ERROR pass failed: {exc!r}")


if __name__ == "__main__":
    sys.exit(main())
