---
name: make-a-bot
description: Create, change or remove one of this team's bots through {{ if .Values.botFather.pullRequests }}a pull request{{ else }}a commit{{ end }} to the profiles repository.
version: 1.0.0
metadata:
  hermes:
    tags: [botfather, profiles]
    category: botfather
---

# Make a bot

A bot is one folder, `$PROFILES_PATH/<bot>/`, in the profiles repository
`$PROFILES_REPOSITORY`. The folder's name is the bot's profile name: 1 to 64
characters, lowercase letters, digits, `-` and `_`, and the first character is a letter
or a digit. `default`, `botfather` and `unrouted-reject` are reserved.

## 1. Get the repository

```sh
cd /opt/data/workspace
if [ -d profiles-repo/.git ]; then
  git -C profiles-repo fetch origin "$PROFILES_REF" && git -C profiles-repo checkout -B "$PROFILES_REF" "origin/$PROFILES_REF"
else
  git clone --branch "$PROFILES_REF" "$PROFILES_REPOSITORY" profiles-repo
fi
cd profiles-repo
{{- if .Values.botFather.pullRequests }}
git checkout -b bot/<bot>-<short-change>
{{- end }}
```

## 2. Write the folder

```
$PROFILES_PATH/<bot>/
  distribution.yaml   required
  SOUL.md             the bot's instructions
  config.yaml         model, tools, MCP servers
  routes.yaml         where the bot answers in Slack
  skills/<name>/SKILL.md   optional
  cron/jobs.json      optional scheduled jobs; they arrive paused
```

### distribution.yaml

```yaml
name: <bot>
version: 1.0.0
description: "<one line: what the bot does>"
env_requires:            # every credential the bot uses, for the reviewer
  - name: LINEAR_API_KEY
    description: "Linear, read-only. 1Password field: LINEAR_API_KEY_<BOT>"
    required: true
```

Bump `version` on every change.

### SOUL.md

Write it as instructions to the bot, in the second person:

- who it is and who it serves;
- what it does, step by step if the work has steps;
- what it does not do, and what it says instead;
- how it reports: format, length, which channel.

### config.yaml

```yaml
# The chart adds the model (if absent) and the secret source. Never write `secrets:`.
# model:
#   default: claude-sonnet-5-5
agent:
  disabled_toolsets: [terminal, file, code_execution]   # drop what the bot does not need
mcp_servers:
  analytics:
    url: "http://analytics-mcp:8080/mcp"                 # an MCP server in this namespace
    headers:
      Authorization: "Bearer ${ANALYTICS_MCP_TOKEN}"
```

### Credentials

The bot reads credentials from the team's Secrets. A field `NAME_<BOT>` (upper case,
`-` as `_`) reaches only this bot, as `NAME`; a plain `NAME` reaches every bot. Only
names that end in `_API_KEY`, `_TOKEN`, `_SECRET`, `_KEY` or `_PASSWORD` can be given to
one bot. Name each field {{ if .Values.botFather.pullRequests }}in the pull request{{ else }}to the admin{{ end }}; a person adds it to 1Password.

### routes.yaml

Slack IDs only, never names. Ask the admin for the channel ID (channel details, at the
bottom) and member IDs (profile, "Copy member ID").

```yaml
channels: ["C0123456789"]          # everyone in these channels gets this bot
users: ["U0123456789"]             # these people get this bot everywhere
userChannels:                      # these people, only in these channels
  - { user: "U0123456789", channel: "C0123456789" }
```

- A user route beats a channel route.
- Two bots may not claim the same channel, user, or user and channel. The sync then
  keeps the old routes and reports the error.
- A bot that posts scheduled reports needs a `channels` route to that channel.
- The team's Slack app must be invited to the channel.
- Every user in a route must be allowed to use the app at all, unless the deployment
  allows every member of the workspace (see "This deployment" in your instructions).
  If a user is not allowed, say so {{ if .Values.botFather.pullRequests }}in the pull request{{ else }}to the admin{{ end }}, because that list is in the
  deployment's values.
{{- if .Values.botFather.pullRequests }}

## 3. Open the pull request

```sh
git add "$PROFILES_PATH/<bot>"
git commit -m "<bot>: <what changed>"
git push -u origin HEAD
gh pr create --fill --base "$PROFILES_REF"
```

Describe: what the bot does, where it answers, every credential field to add, and
anything the deployment must change (a new MCP server, a user to allow).
{{- else }}

## 3. Commit and push

Show the admin the change (`git diff`) and wait for their yes. Then:

```sh
git add "$PROFILES_PATH/<bot>"
git commit -m "<bot>: <what changed>"
git pull --rebase origin "$PROFILES_REF"
git push origin HEAD:"$PROFILES_REF"
```

If the push is refused, do not force it: tell the admin. Tell them every credential
field to add, and anything the deployment must change (a new MCP server, a user to
allow).
{{- end }}

## 4. After the {{ if .Values.botFather.pullRequests }}merge{{ else }}push{{ end }}

Within a few minutes, read `/opt/data/.profile-sync/status.json`. Installed is not
the same as active: a change to the routes takes effect only after the gateway restarts.
The bot is active when:

- the bot is in `active`,
- `restartPending` is `false`,
- and `errors` does not name the bot.

If the bot is in `profiles` but not yet in `active`, read the file again a few minutes
later. Tell the admin the result.

## Remove a bot

Delete its folder in {{ if .Values.botFather.pullRequests }}a pull request{{ else }}a commit{{ end }}. Do not delete the last file in
`$PROFILES_PATH/`: when that folder is missing, the sync changes nothing. The sync
removes the bot's routes, and after the gateway restarts it deletes the profile, with
its memory and sessions. Say so {{ if .Values.botFather.pullRequests }}in the pull request{{ else }}to the admin before you push{{ end }}.
