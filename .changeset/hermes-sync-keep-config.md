---
'hermes-multi-profile': patch
---

Keep the settings that Hermes writes to BotFather's `config.yaml`, for example the home channel from `/sethome`. The sync now changes only the chart's keys and the routes, and restarts the gateway only when it changed the file.
