# GitHub Copilot Instructions for Interledger Charts

- **Purpose**: Hosts Helm charts for Interledger, published to `oci://ghcr.io/interledger/charts`; all charts depend on the shared common library (see [README.md](README.md)).
- **Repo layout**: charts/ holds individual charts; each released chart has a package.json that holds its version for changesets; docs/ holds the frozen GitHub Pages Helm repository; do not add to docs/interledger.
- **Versioning**: Every pull request that changes a chart adds a changeset (`pnpm changeset`). [.github/workflows/changeset-check.yml](.github/workflows/changeset-check.yml) fails pull requests that change a chart without one.
- **Releasing**: [.github/workflows/release.yml](.github/workflows/release.yml) opens the chore: release charts pull request. Its merge tags `<chart>@<version>`, creates GitHub releases and pushes the charts to GHCR.
- **Chart versions**: [scripts/sync-chart-versions.mjs](scripts/sync-chart-versions.mjs) copies the version from package.json to Chart.yaml. appVersion is the application version; change it by hand.
- **New charts**: Place under charts/, include Chart.yaml, package.json, .helmignore (excluding package.json and CHANGELOG.md) and a README; add the chart to [pnpm-workspace.yaml](pnpm-workspace.yaml); add helm-unittest suites where possible.
- **Common library changes**: Update dependent test charts (e.g., charts/tests/common-unittests and charts/examples/*) in the same PR.
- **Helm unit tests CI**: [.github/workflows/unit-tests.yml](.github/workflows/unit-tests.yml) discovers charts (excluding charts/docs/tests/common) and, for each, runs `helm unittest` plus `helm template <chart> | kubeconform -strict -summary -ignore-missing-schemas` inside the chartvalidator container.
- **Local validation tip**: Mirror the CI by running helm unittest for the chart and kubeconform against templated output before pushing.
- **Meta**: If you discover missing or outdated guidance, propose updates to this file in your PR to keep agent instructions fresh.
