# Interledger Charts repository

Repository for managing all the Interledger related Helm charts in a uniform manner. The charts are published as OCI artifacts to the GitHub Container Registry.

All charts heavily depend on the common interledger helm library which attempts to normalise the way in which we produce charts.

## Using the charts

Install a chart:
```
helm install rafiki oci://ghcr.io/interledger/charts/rafiki --version 3.2.1
```

Use a chart as a dependency:
```yaml
dependencies:
  - name: common
    version: 0.11.0
    repository: oci://ghcr.io/interledger/charts
```

The Helm repository at `https://interledger.github.io/charts/interledger` is frozen. It keeps serving the versions it has, but new versions are only published to `oci://ghcr.io/interledger/charts`.

# Repository maintenance notes

## Releasing

Every pull request that changes a chart adds a changeset:

```
pnpm install
pnpm changeset
```

Pick the chart, the bump (patch, minor or major), and write one line for its CHANGELOG. A pull request that changes files under a chart without a release adds an empty changeset (`pnpm changeset --empty`). The Changeset check workflow fails a pull request that changes a chart without a changeset.

The Release workflow runs on every push to `main`.

- When changesets are present, it opens or updates the **chore: release charts** pull request. That pull request bumps each changed chart's `version` in `Chart.yaml` and `package.json`, and its CHANGELOG. `appVersion` is not changed. The workflow then starts the Helm unit tests on it.
- When that pull request is merged, the workflow tags each new version as `<chart>@<version>` and creates a GitHub release. It then pushes the charts to `oci://ghcr.io/interledger/charts/<chart>`. A version that is already in the registry is not pushed again.

## Contribution guide

### Contributing

1. **Fork and branch**: Create a feature branch from `main`
2. **Commit conventions**: Use [Conventional Commits](https://www.conventionalcommits.org/) format (e.g., `feat:`, `fix:`, `docs:`)
3. **Testing**: Always that tests are provided for new features and passing tests are included in the contribution
4. **Pull requests**: 
  - Provide a clear description of changes
  - Add a changeset for every chart you change
  - Link related issues where applicable

For detailed contribution guidelines, see the [Interledger Contributing Guide](https://github.com/interledger/rafiki) part of the Rafiki repository.