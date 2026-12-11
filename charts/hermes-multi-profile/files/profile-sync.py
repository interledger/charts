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
4. Write the default profile's config.yaml: the chart's BotFather config plus
   `gateway.profile_routes`, built from the admins, every bot's routes.yaml and the
   catch-all route. The gateway reads its routes only when it starts, so when they
   change, the sync asks it to restart over its control socket (`pause-for-update`):
   it finishes running turns (agent.restart_drain_timeout), exits, and its supervisor
   starts it again.

It writes what it did to /opt/data/.profile-sync/status.json, which BotFather reads.
"""

import argparse
import base64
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
from pathlib import Path

from ruamel.yaml import YAML

HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
STATE_DIR = HOME / ".profile-sync"
REPO_DIR = STATE_DIR / "repo"
STAGED_DIR = STATE_DIR / "staged"
STATE_FILE = STATE_DIR / "state.json"
STATUS_FILE = STATE_DIR / "status.json"
SETTINGS_FILE = Path(os.environ.get("PROFILE_SYNC_SETTINGS", "/config/profile-sync.json"))
GIT_TOKEN_FILE = Path(os.environ.get("PROFILES_GIT_TOKEN_FILE", "/var/run/secrets/team/PROFILES_GIT_TOKEN"))

# Hermes' own rule for a profile name, plus the names this chart reserves.
PROFILE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
RESERVED_NAMES = {"default", "botfather"}

yaml = YAML(typ="safe", pure=True)
yaml.default_flow_style = False


class SyncError(Exception):
    pass


def log(message):
    print(f"[profile-sync] {message}", file=sys.stderr, flush=True)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_yaml(path):
    with open(path, encoding="utf-8") as handle:
        return yaml.load(handle)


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
    log("$ " + " ".join(args))
    proc = subprocess.run(args, capture_output=True, text=True, timeout=600, **kwargs)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise SyncError(f"{args[0]} {args[1] if len(args) > 1 else ''} failed: " + " | ".join(detail))
    return proc.stdout


# --- 1. git ------------------------------------------------------------------------


def git(*args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    command = ["git"]
    if GIT_TOKEN_FILE.is_file():
        token = GIT_TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            command += ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
    return run(command + ["-C", str(REPO_DIR), *args], env=env)


def fetch(settings):
    REPO_DIR.mkdir(parents=True, exist_ok=True)
    if not (REPO_DIR / ".git").exists():
        git("init", "--quiet")
    remotes = git("remote").split()
    git("remote", "set-url" if "origin" in remotes else "add", "origin", settings["repository"])
    git("fetch", "--quiet", "--depth", "1", "origin", settings["ref"])
    git("checkout", "--quiet", "--force", "FETCH_HEAD")
    git("clean", "--quiet", "-fdx")
    return git("rev-parse", "HEAD").strip()


# --- 2. stage, install, update -------------------------------------------------------


def bots_in_repo(settings, status):
    root = REPO_DIR / settings["path"]
    bots = {}
    if not root.is_dir():
        status["errors"].append(f"{settings['path']}/ does not exist in the repository")
        return bots
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if not (folder / "distribution.yaml").is_file():
            continue
        name = folder.name
        if not PROFILE_NAME.match(name):
            status["errors"].append(f"{name}: not a valid profile name (lowercase letters, digits, - and _)")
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


def stage(name, folder, settings):
    target = STAGED_DIR / name
    tmp = STAGED_DIR / f".{name}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    shutil.copytree(folder, tmp, symlinks=True)
    (tmp / "config.yaml").write_text(dump_yaml(patched_config(folder, settings)), encoding="utf-8")
    shutil.rmtree(target, ignore_errors=True)
    os.replace(tmp, target)
    return target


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


def apply_bots(bots, settings, state, status):
    managed = state.setdefault("profiles", {})
    for name, folder in bots.items():
        try:
            staged = stage(name, folder, settings)
            new_hash = digest(staged)
            exists = (HOME / "profiles" / name).is_dir()
            if exists and name not in managed:
                # Adopt our own install after a lost state file; refuse anything else.
                if installed_source(name) != str(staged):
                    raise SyncError("a profile with this name exists and was not installed by this sync")
            if not exists:
                run(["hermes", "profile", "install", str(staged), "--name", name, "--yes"])
                status["installed"].append(name)
            elif managed.get(name) != new_hash:
                run(["hermes", "profile", "update", name, "--force-config", "--yes"])
                status["updated"].append(name)
            managed[name] = new_hash
        except (SyncError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            status["errors"].append(f"{name}: {exc}")

    for name in sorted(set(managed) - set(bots)):
        try:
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
        if user and user not in allowed:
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


def write_default_config(settings, routes):
    config = read_json(settings["defaultConfigFile"], None)
    if config is None:
        raise SyncError(f"cannot read {settings['defaultConfigFile']}")
    config.setdefault("gateway", {})["profile_routes"] = routes
    return write_if_changed(HOME / "config.yaml", dump_yaml(config))


def restart_gateway(status):
    """Ask the running gateway to drain and restart, so it reads the new routes."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(10)
            conn.connect(str(HOME / "gateway.sock"))
            conn.sendall(json.dumps({"verb": "pause-for-update", "id": 1}).encode() + b"\n")
            answer = json.loads(conn.makefile().readline() or "{}")
        if not answer.get("ok"):
            raise SyncError(answer.get("error", "no answer"))
        log(f"asked the gateway to restart for the new routes: {answer.get('result')}")
        status["gatewayRestarted"] = True
    except (OSError, ValueError, SyncError) as exc:
        status["errors"].append(f"routes changed, but the gateway restart failed: {exc}")


# --- one pass ------------------------------------------------------------------------


def sync_once(settings, first_pass):
    STAGED_DIR.mkdir(parents=True, exist_ok=True)
    state = read_json(STATE_FILE, {})
    status = {"time": now(), "repository": settings["repository"], "ref": settings["ref"],
              "commit": None, "installed": [], "updated": [], "deleted": [], "errors": [], "warnings": []}
    fetched = False
    if not settings["repository"]:
        # No profiles repository: BotFather alone. Every bot this sync installed goes.
        fetched = True
        shutil.rmtree(REPO_DIR, ignore_errors=True)
    else:
        try:
            status["commit"] = state["commit"] = fetch(settings)
            fetched = True
        except (SyncError, OSError, subprocess.TimeoutExpired) as exc:
            status["errors"].append(f"fetch: {exc}")

    bots = bots_in_repo(settings, status) if (REPO_DIR / ".git").exists() else {}
    if fetched:
        apply_bots(bots, settings, state, status)
    served = set(state.get("profiles", {}))

    routes = build_routes(bots, served, settings, status)
    if routes is None:
        routes = state.get("routes")
        if routes is None:
            routes = build_routes({}, set(), settings, {"errors": [], "warnings": []})
        status["errors"].append("routes: kept the last good route set")
    else:
        state["routes"] = routes
    if write_default_config(settings, routes):
        status["routesChanged"] = True
        log(f"wrote {HOME / 'config.yaml'} with {len(routes)} routes")
        if not first_pass:
            restart_gateway(status)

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
