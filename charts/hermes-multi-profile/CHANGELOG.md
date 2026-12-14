# hermes-multi-profile

## 0.5.1

### Patch Changes

- d1415bb: Keep the settings that Hermes writes to BotFather's `config.yaml`, for example the home channel from `/sethome`. The sync now changes only the chart's keys and the routes, and restarts the gateway only when it changed the file.

## 0.5.0

### Minor Changes

- ce032ad: Add `botFather.pullRequests`. Set it to `false` to let BotFather commit to the profiles branch and push, after the admin agrees, instead of opening a pull request.

## 0.4.1

### Patch Changes

- 7729f32: Lower the default CPU requests to 30m. The limits do not change.

## 0.4.0

### Minor Changes

- db7e35f: Add `slack.allowAllUsers`, which lets every member of the Slack workspace use the app; the routes still decide which bot answers.

## 0.3.0

### Minor Changes

- 11bddb1: BotFather now knows its deployment (admins, allowed users, Slack workspace) and starts each conversation by checking the sync status, the team's bots and open pull requests.

## 0.2.0

### Minor Changes

- fabf502: Make `dm` optional in `botFather.admins`: the sync gets the ID of each admin's direct message with the app from Slack, and keeps it.

## 0.1.1

### Patch Changes

- 536e938: Lower the default resources of the Hermes container to a limit of 1 CPU and 2Gi of memory, and a request of 100m CPU and 512Mi.

## 0.1.0

### Minor Changes

- 50a176c: Add the hermes-multi-profile chart: one Hermes Agent per team that serves many bots from a profiles repository, with BotFather as the default profile that manages the other bots through pull requests.
