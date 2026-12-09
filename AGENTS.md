# interledger/charts: agent guide

Read [README.md](./README.md) first. This file holds the rules that keep the
charts and their release working. Keep it current: a change that makes a
statement here wrong updates this file in the same pull request.

## Purpose

This repository holds the shared Interledger Helm charts and publishes them to
`oci://ghcr.io/interledger/charts/<chart>`. Charts in other repositories depend
on `common` from there.

## Layout

| Path | What it is |
|---|---|
| `charts/common/` | The library chart. Every chart here, and many charts in other repositories, depend on it |
| `charts/<chart>/` | A chart. A chart with a `package.json` is released; the file holds its version for changesets |
| `charts/tests/` | Test charts for `common` (`file://` dependency). Not released |
| `charts/examples/` | Example charts for `common`. Not released |
| `.changeset/` | Pending changesets and the changesets config |
| `scripts/sync-chart-versions.mjs` | Copies the version from `package.json` to `Chart.yaml` |
| `docs/` | The frozen GitHub Pages Helm repository. Do not add to it |

## Release flow

1. A pull request that changes a released chart adds a changeset
   (`pnpm changeset`). `changeset-check.yml` fails the pull request without
   one. For a change under a chart that needs no release, add an empty
   changeset (`pnpm changeset --empty`).
2. On push to `main`, `release.yml` opens or updates the
   **chore: release charts** pull request. It bumps `package.json`,
   `Chart.yaml` `version` and `CHANGELOG.md`, and starts `unit-tests.yml` on
   it.
3. A person merges that pull request. `release.yml` then tags
   `<chart>@<version>`, creates a GitHub release and pushes the chart to GHCR.
   A version that is already in GHCR is skipped.

## Rules

- **Do not edit `version` by hand.** The release pull request sets it in
  `package.json` and `Chart.yaml`. `appVersion` is the application's version;
  set it by hand, and the release never changes it.
- **Never overwrite a published version.** A version in GHCR is immutable.
  Fix forward with a new version.
- **Bump `common` with care.** A changed template signature or values
  contract is a major change. Add a test to the test chart in
  `charts/tests/` for every template change.
- **A template change comes with tests** in the chart's `tests/` folder
  (helm-unittest), where the chart has one.
- **Keep the vendored dependency current.** `helm package` uses the committed
  `charts/<chart>/charts/*.tgz` and does not download dependencies. After a
  change to `dependencies` in `Chart.yaml`, run `helm dependency update` and
  commit `Chart.lock` and the `.tgz`.
- **Keep packaging files out of the chart.** Each released chart's
  `.helmignore` lists `package.json`, `CHANGELOG.md` and `node_modules/`.
- **A new released chart** needs `Chart.yaml`, `package.json` (its starting
  version, `"private": true`), `.helmignore`, a README and helm-unittest
  suites. `pnpm-workspace.yaml` picks up every `charts/*` folder with a
  `package.json`.
- **Refer to charts generically** in this file, `.coderabbit.yaml` and
  `renovate.json` (released chart, library chart, test chart), so that adding,
  renaming or removing a chart does not change them.
- **No `pull_request_target` workflows.** They run with write access on
  code from the pull request. The workflows here run on `push` and
  `pull_request`.
- **A push made with `GITHUB_TOKEN` starts no workflows.** That is why
  `release.yml` starts `unit-tests.yml` on the release pull request with
  `gh workflow run`.

## Consumers

- Dependency: `repository: oci://ghcr.io/interledger/charts` (Helm adds the
  chart name).
- Argo CD: `repoURL` must name the chart itself
  (`oci://ghcr.io/interledger/charts/<chart>`), with `chart: <chart>`. GHCR
  has no repository at the bare `.../charts` path.
- The Pages URL `https://interledger.github.io/charts/interledger` still
  serves the old versions and gets no new ones.

## Validate a change

| Change in | Run |
|---|---|
| a chart's templates or values | `helm unittest charts/<chart>`, then `helm template charts/<chart> \| kubeconform -strict -summary -ignore-missing-schemas` |
| `charts/common/` | the above for the test charts in `charts/tests/` and every released chart. CI does not run the test charts: `unit-tests.yml` skips charts under `tests/` |
| `Chart.yaml` dependencies | `helm dependency update charts/<chart>`, then `helm lint charts/<chart>` |
| versioning | `pnpm install`, add a test changeset, `pnpm run version`, check the diff, then discard it |

CI runs the helm-unittest and kubeconform checks in
`ghcr.io/interledger/builders/chartvalidator` (`unit-tests.yml`).
