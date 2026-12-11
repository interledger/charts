"""Print the team's mounted Secrets as KEY='value' lines for Hermes' command secret source.

Hermes runs this once per profile when it loads the profile (secrets.command in each
profile's config.yaml). Each argument is a folder of Secret files, one file per key, or a
folder of such folders (/var/run/secrets/extra/<secret>/). Hermes gives a key
NAME_<PROFILE> to that profile as NAME, so one output serves every profile.

Hermes parses one KEY=VALUE per line and strips one layer of matching quotes. A value
over several lines cannot pass that way, so it is skipped.
"""

import os
import re
import sys

# Keys the chart hands to the gateway itself. A bot that held the Slack token would
# start a second Slack poller on it, which Hermes parks as a duplicate credential. The
# git tokens belong to the sync and to BotFather's gh wrapper, which read their files.
RESERVED = {
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "API_SERVER_KEY",
    "PROFILES_GIT_TOKEN",
    "BOTFATHER_GITHUB_TOKEN",
}

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def keys_in(folder):
    try:
        entries = sorted(os.listdir(folder))
    except OSError:
        return
    for entry in entries:
        if entry.startswith("."):
            continue
        path = os.path.join(folder, entry)
        if os.path.isdir(path):
            yield from keys_in(path)
        elif NAME.match(entry) and entry not in RESERVED:
            yield entry, path


def main(folders):
    seen = set()
    for folder in folders:
        for name, path in keys_in(folder):
            if name in seen:
                continue
            try:
                with open(path, encoding="utf-8") as handle:
                    value = handle.read().rstrip("\r\n")
            except (OSError, UnicodeDecodeError):
                continue
            if "\n" in value or "\r" in value:
                continue
            seen.add(name)
            print(f"{name}='{value}'")


if __name__ == "__main__":
    main(sys.argv[1:])
