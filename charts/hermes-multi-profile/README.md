# hermes-multi-profile

This chart runs one [Hermes Agent](https://github.com/NousResearch/hermes-agent) for a
team. The agent serves many bots. Each bot is a Hermes *profile*: its own
instructions, tools, memory and Slack channels. All bots run in one pod, because most
bots are idle most of the time.

```bash
helm install example-team oci://ghcr.io/interledger/charts/hermes-multi-profile \
  -n example-team -f my-values.yaml
```

`values.example.yaml` shows a complete team. With the defaults alone, the pod runs
BotFather with no other bots, no Slack and no sync.

The chart knows one bot: **BotFather**. BotFather creates, changes and removes the
team's other bots. It does this through pull requests to the team's *profiles
repository*. The chart knows nothing about the other bots, their channels or their
users.

## How it works

```
profiles repository (git)                       1Password item of the team
  profiles/analyticsbot/  distribution.yaml       ANTHROPIC_API_KEY
                          SOUL.md                 SLACK_BOT_TOKEN, SLACK_APP_TOKEN
                          config.yaml             LINEAR_API_KEY_ANALYTICSBOT
                          routes.yaml             BOTFATHER_GITHUB_TOKEN
  profiles/<bot>/         ...                     ...
        │ profile-sync: install, update, delete          │ 1Password operator
        ▼                                                ▼
pod <release> ── hermes: one gateway, one Slack app, every bot
  /etc/hermes             managed scope: settings no bot can change (read-only)
  /opt/data               BotFather (the default profile) and its routes
  /opt/data/profiles/<b>  one folder per bot
  /var/run/secrets/team   the team's Secret, one file per key
  /var/run/secrets/extra  more Secrets, for example the tokens of an MCP server
```

Three places hold the configuration:

| Place | Holds | Changes by |
|---|---|---|
| This chart | BotFather, the sync, the managed scope, the pod and its network | A chart release |
| The deployment's values (one file per team) | The 1Password item, the profiles repository, the Slack workspace, the users who may use the bots, the admins, the extra Secrets | A change to the deployment, for example in the GitOps repository |
| The profiles repository (one per team) | Every other bot, and the Slack channels and users of each bot | A pull request, usually from BotFather |

### The bots come from git

Each folder under `profiles.path` with a `distribution.yaml` is one bot. The folder
name is the bot's profile name. The `profile-sync` script does these steps at pod start
(in the `sync` init container) and every `profiles.syncInterval` seconds (in the
`profile-sync` container):

1. Fetch the repository at `profiles.ref`. The sync sends `PROFILES_GIT_TOKEN` only to
   an `https://` repository.
2. Install each new folder with `hermes profile install`. Update each changed folder
   with `hermes profile update --force-config`. Git always wins: when a file that the
   distribution owns (`SOUL.md`, `config.yaml`, `mcp.json`, `skills`) changes on the
   volume, the next sync puts back the file from git. A skill that the bot learned
   itself stays.
3. Delete each bot that the sync installed and the repository no longer has, after the
   gateway runs with routes that do not name the bot. The sync does not touch a
   profile that a person made by hand, or one that was installed again from another
   source.
4. Put the chart's BotFather settings and the Slack routes into BotFather's
   `config.yaml`. Hermes also writes its own settings to this file, for example the
   home channel that `/sethome` sets. The sync keeps those keys and changes only its
   own. When the sync changes the file, it restarts the gateway through its control
   socket. Hermes reads its routes only when it starts. The restart lets running turns finish first
   (`agent.restart_drain_timeout` in the managed scope). The sync tries the restart
   again on each pass until the gateway runs with a new process ID.

When `profiles.path` is missing, or two bots claim one route, the revision is not
applied in full: the last good routes stay, and the sync deletes nothing. Keep a file
such as `README.md` in `profiles.path`, so that the folder stays when the last bot
goes. When `profiles.repository` is empty, the sync deletes nothing either.

The sync writes its last result to `/opt/data/.profile-sync/status.json`: the commit,
the bots it installed, updated and deleted, and every error. `active` lists the bots
that the gateway serves now, and `restartPending` is `true` until the gateway restarts
with new routes. BotFather reads this file.

Hermes keeps each bot's memory, sessions and state on the volume. An update does not
touch them. A delete removes them.

### A bot's folder

```
profiles/<bot>/
  distribution.yaml   name, version, description, env_requires (the credentials the bot needs)
  SOUL.md             the bot's instructions
  config.yaml         model, tools (agent.disabled_toolsets), MCP servers (mcp_servers)
  routes.yaml         where the bot answers in Slack (read by the sync, not by Hermes)
  skills/             optional
  cron/jobs.json      optional; Hermes installs new jobs paused
```

The sync adds two settings to each bot's `config.yaml`:

- `secrets.command`: every bot reads the team's Secrets through the same command.
  A bot cannot set its own.
- `model`, when the bot sets none: `model.provider` and `model.name` from the values.
  The default is `claude-sonnet-5-5`.

### Credentials

Each bot reads the mounted Secrets through Hermes' command secret source
(`files/team-secrets.py`):

- A plain key, for example `ANTHROPIC_API_KEY`, reaches every bot.
- A key `NAME_<BOT>`, for example `LINEAR_API_KEY_ANALYTICSBOT`, reaches only that bot,
  as `NAME`. Hermes does this only for names that end in `_API_KEY`, `_TOKEN`,
  `_SECRET`, `_KEY` or `_PASSWORD`.
- Do not use both forms for one name. The plain key wins.
- The chart keeps its own keys away from the bots: `SLACK_BOT_TOKEN`,
  `SLACK_APP_TOKEN`, `API_SERVER_KEY`, `PROFILES_GIT_TOKEN` and
  `BOTFATHER_GITHUB_TOKEN`. A bot that holds the Slack token starts a second Slack
  connection, and Hermes stops that bot.

Hermes reads a bot's secrets once, when it loads the bot. The 1Password operator
restarts the pod when the item changes (`operator.1password.io/auto-restart`). Add a
new bot's credentials to 1Password before you merge the bot.

All bots run as one Unix user in one pod. A bot can read every file in the mounted
Secrets. The separation between bots is the team: one pod per team. Inside a team, the
bots' instructions set their limits.

### Slack

One Slack app per team. The gateway holds it for every bot. `gateway.profile_routes`
sends each message to one bot. The sync builds the routes:

| Route | From | Score |
|---|---|---|
| Admin's user ID and that admin's DM → BotFather | `botFather.admins` | 22 |
| A user in a channel → a bot | `userChannels` in the bot's `routes.yaml` | 22 |
| A user, everywhere → a bot | `users` in the bot's `routes.yaml` | 18 |
| A channel → a bot | `channels` in the bot's `routes.yaml` | 6 |
| Every other message → reject, or a bot | `botFather.unrouted` | 2 |

Hermes uses the route with the highest score. Every route carries the workspace ID
(`slack.workspaceId`), because Slack member IDs are unique only in one workspace.

- An admin route names the DM, not only the user. A route on the user alone would beat
  every channel route, and the admin would get BotFather in every channel. The values
  need only the admin's member ID: the sync gets the DM's ID once from Slack
  (`conversations.open`) and keeps it in its state file. Until it has the ID, the admin
  gets no route, and `status.json` shows the error.
- The last route makes the chart fail closed. Without it, a message that matches no
  route goes to the default profile, which is BotFather.
- The sync refuses a route set in which two bots claim the same channel, user, or user
  and channel. It keeps the last good routes and reports the error.
- A route chooses a bot. It does not give access. `slack.allowedUsers` decides who may
  use the Slack app at all. `slack.allowAllUsers: true` lets every member of the
  workspace use it, for a bot that answers a whole channel. The routes still apply: a
  message that matches no route gets `botFather.unrouted`, and BotFather answers only
  its admins in their DMs.
- A scheduled job has no sender. A bot that posts scheduled reports needs a `channels`
  route to that channel.

### MCP servers

A bot reaches data through MCP servers that run as their own Deployments in the same
namespace. The bot's `config.yaml` says how to connect:

```yaml
mcp_servers:
  analytics:
    url: "http://analytics-mcp:8080/mcp"
    headers:
      Authorization: "Bearer ${ANALYTICS_MCP_TOKEN}"
```

- The MCP server's own chart holds its data credential and the tokens of its clients,
  in two Secrets. Name the client-token Secret in `secrets.extraSecrets`. The bot gets
  its token as `ANALYTICS_MCP_TOKEN` from the key `ANALYTICS_MCP_TOKEN_<BOT>`.
- `networkPolicy.allowSameNamespace` lets the pod reach its neighbours. The MCP
  server's own NetworkPolicy admits only pods with the label
  `app.kubernetes.io/name: hermes-multi-profile`.
- A bot that needs only MCP tools needs no terminal or file tools. Set
  `agent.disabled_toolsets: [terminal, file, code_execution]`. The MCP tools stay.

### BotFather

BotFather is the default profile. The chart writes its instructions
(`files/botfather/SOUL.md`) and its `make-a-bot` skill. It adds what it knows about the
deployment: the release, the Slack workspace, the admins and the users allowed to use
the app. Put what the chart cannot know, such as what the team does and which systems it
uses, in `botFather.extraInstructions`.

When an admin starts a conversation, BotFather reads the sync status, lists the bots in
the profiles repository and the open pull requests, and answers with what it found.

To make a bot, BotFather:

1. clones the profiles repository into `/opt/data/workspace/profiles-repo`;
2. writes the bot's folder on a branch and pushes it;
3. opens a pull request with `gh`, and names each credential a person must add to
   1Password.

A person reviews and merges the pull request. The sync installs the bot. BotFather
uses `BOTFATHER_GITHUB_TOKEN`. Give that token write access to the profiles repository
only.

With `botFather.pullRequests: false`, BotFather shows the admin the change, and after
the admin agrees, commits it to `profiles.ref` and pushes. Use it for a team that lets
BotFather maintain its profiles repository. The token must be allowed to push to that
branch.

## Values

| Value | Meaning |
|---|---|
| `secrets.itemPath` | The team's 1Password item, `vaults/<vault>/items/<item>` |
| `secrets.existingSecret` | An existing Secret instead of the 1Password item. With neither, the pod waits for a Secret named after the release |
| `secrets.extraSecrets` | More Secrets in this namespace that the bots read, for example MCP client tokens |
| `profiles.repository`, `.ref`, `.path` | The profiles repository. Empty runs BotFather alone, with no sync; bots installed before stay, without routes |
| `profiles.syncInterval` | Seconds between syncs. `0` syncs only at pod start |
| `model.provider`, `model.name` | The model of every bot that sets none. A full model ID |
| `slack.enabled`, `.workspaceId`, `.allowedUsers`, `.allowAllUsers` | The team's Slack app. Off by default; `workspaceId` is required when on |
| `botFather.admins` | `{ user }` entries, member IDs: the users who reach BotFather, in their DM with the app. An optional `dm` skips the lookup in Slack |
| `botFather.unrouted` | `reject`, or the bot that answers unrouted messages. Never BotFather |
| `botFather.pullRequests` | `true`: BotFather opens pull requests. `false`: it pushes to `profiles.ref` after the admin agrees |
| `botFather.extraInstructions`, `botFather.config` | Additions to BotFather's instructions and Hermes config |
| `apiServer.enabled` | Hermes' HTTP API on 127.0.0.1, for tests. A bot answers at `/p/<bot>/v1/...` with `API_SERVER_KEY_<BOT>` |
| `managed.config` | Hermes settings that no bot can change |
| `networkPolicy.*` | The pod's egress |
| `tools` | Pinned tools that `prepare` installs. BotFather uses `gh` |

The keys that the team's 1Password item must hold are listed in `values.yaml`, above
`secrets`.

## Operate

- **See what the sync did.** Read `/opt/data/.profile-sync/status.json`, or the logs of
  the `profile-sync` container.
- **See the gateway.** The gateway writes to `/opt/data/logs/agent.log`.
  `/opt/data/gateway_state.json` lists the bots it serves.
- **Add, change or remove a bot.** Ask BotFather, or open a pull request to the
  profiles repository. Do not edit files under `/opt/data/profiles/`.
- **Add a credential.** Add the field to the 1Password item. The operator restarts the
  pod.
- **A bot does not answer in a channel.** Check that the Slack app is in the channel,
  that the bot has a route to the channel, that the user is in `slack.allowedUsers` (or `slack.allowAllUsers` is on), and
  that `status.json` has no route error.
