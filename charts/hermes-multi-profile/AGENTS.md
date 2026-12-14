# AGENTS.md: charts/hermes-multi-profile

Read [README.md](README.md) first. This file tells an agent where the parts are, which
rules keep the chart correct, and how to test a change. The repository's
[AGENTS.md](../../AGENTS.md) holds the release rules: a change to this chart adds a
changeset, and the release pull request sets `version`.

## Map

| File | What it is |
|---|---|
| `templates/deployment.yaml` | The pod: `prepare` and `sync` init containers, the `hermes` gateway, the `profile-sync` loop |
| `templates/configmap.yaml` | Every file the pod starts from: managed scope, BotFather's config, the sync settings, the scripts |
| `templates/_helpers.tpl` | Names, validation, the secrets command, the shared sync container |
| `files/profile-sync.py` | Fetch the profiles repository; install, update and delete bots; build the Slack routes; restart the gateway when the routes change |
| `files/team-secrets.py` | Print the mounted Secrets as `KEY='value'` lines for Hermes' command secret source |
| `files/botfather/SOUL.md` | BotFather's instructions. Rendered with `tpl`; `$PROFILES_*` placeholders are replaced at render; `hmp.botfatherContext` appends the deployment's facts |
| `files/botfather/skills/make-a-bot/SKILL.md` | How BotFather writes a bot and opens the pull request, or pushes when `botFather.pullRequests` is `false`. Rendered with `tpl` |
| `tests/*_test.yaml` | helm-unittest suites, one per property |
| `tests/scripts_test.py` | Python tests for the two scripts |
| `values.example.yaml` | A complete team; the fixture for the unit tests |

## Rules

1. **The chart knows only BotFather.** Do not add a value that names a bot, a channel
   or a bot's credential. That belongs in the profiles repository or the deployment's
   values. Keep names of real teams, workspaces and repositories out of the defaults,
   the tests and the README.
2. **No bot gets a credential from the environment.** Bots read the mounted Secrets
   through `secrets.command`. Under Hermes' multiplexer a secondary profile does not
   see the gateway's environment. Only the gateway's own keys (Slack, the API key) are
   environment variables.
3. **The reserved keys are one list in three places.** `RESERVED` in
   `files/team-secrets.py`, the key list in `values.yaml` above `secrets`, and the test
   in `tests/secrets_test.yaml`. Change all three together. A bot that receives
   `SLACK_BOT_TOKEN` starts a second Slack connection, and Hermes stops that bot.
4. **The secrets command is one string.** `hmp.secretsCommand` in `_helpers.tpl`
   renders it for BotFather and for the sync. Do not copy it.
5. **Reserved profile names.** `default`, `botfather` and `hmp.unroutedProfile`
   (`unrouted-reject`). `RESERVED_NAMES` in `profile-sync.py` and the validation in
   `_helpers.tpl` must agree.
6. **BotFather never gets unrouted messages.** The catch-all route and the validation
   of `botFather.unrouted` keep it that way. An admin route always names the DM.
7. **Hermes reads routes only at start.** The sync restarts the gateway over
   `/opt/data/gateway.sock` (`pause-for-update`) when the routes change. Keep
   `agent.restart_drain_timeout` in the managed scope above 0. With 0, Hermes cuts off
   running turns.
   BotFather's `config.yaml` is shared: Hermes writes its own settings there at
   runtime. The sync changes only the chart's keys and the routes, and restarts only
   when it changed the file. Rebuilding the whole file deletes those settings and
   restarts the gateway after each one.
8. **The sync deletes only what it owns.** It deletes a profile only when Hermes
   records the sync's staging folder as the profile's source, and only after the
   gateway runs with routes that do not name it. It deletes nothing and keeps the last
   good routes when the repository path is missing or the routes conflict, and it
   deletes nothing when `profiles.repository` is empty. Keep these checks: an error in
   one revision, or in the values, must not remove bots and their memory.
9. **The managed scope path is fixed in the pod spec** (`HERMES_MANAGED_DIR`). A
   profile that can change that path can remove every managed setting.
10. **Keep the image tag and `appVersion` the same.** A new Hermes version can change
   the profile CLI, the secret sources or the control socket. Run the kind test below
   before you change it.

## Test a change

From `charts/` in the repository root, as the unit test workflow does:

```bash
helm unittest hermes-multi-profile
helm template hermes-multi-profile | kubeconform -strict -summary -ignore-missing-schemas
helm template hermes-multi-profile -f hermes-multi-profile/values.example.yaml \
  | kubeconform -strict -summary -ignore-missing-schemas
```

The chart must render with its defaults alone: the workflow runs `helm template`
without values. Do not add a `fail` for a value that has no default.

For a change to a script, run its tests in the Hermes image, from this folder:

```bash
docker run --rm -v "$PWD:/chart:ro" -w /chart --entrypoint /opt/hermes/.venv/bin/python \
  nousresearch/hermes-agent:v0.22.5 -m unittest discover -s tests -p '*_test.py'
```

For a change to how the pod runs, test it on a kind cluster. The chart needs no
1Password operator there: set `secrets.existingSecret`. Give the cluster:

- a git server in the namespace with a profiles repository, for example `git daemon`
  in the Hermes image, and `profiles.repository: git://<service>/<repo>.git`;
- a Secret with `ANTHROPIC_API_KEY`, `API_SERVER_KEY` and `API_SERVER_KEY_<BOT>` for
  each bot;
- `apiServer.enabled: true`. Ask a bot with `curl` from the `hermes` container, at
  `http://127.0.0.1:8642/p/<bot>/v1/chat/completions`.

Then check these: a bot installs, a change in git updates it, a removed folder deletes
it, a route change restarts the gateway, and two bots that claim one channel cause an
error in `status.json`.
