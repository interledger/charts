// Sets version in charts/<chart>/Chart.yaml to the version in its
// package.json. appVersion is the version of the application and is not
// changed. `pnpm run version` runs this after `changeset version`.
import { readdirSync, readFileSync, writeFileSync, existsSync } from 'node:fs'
import { join } from 'node:path'

for (const chart of readdirSync('charts')) {
  const pkgPath = join('charts', chart, 'package.json')
  const chartPath = join('charts', chart, 'Chart.yaml')
  if (!existsSync(pkgPath) || !existsSync(chartPath)) continue
  const { version } = JSON.parse(readFileSync(pkgPath, 'utf8'))
  const before = readFileSync(chartPath, 'utf8')
  const after = before.replace(/^version:.*$/m, `version: ${version}`)
  if (after !== before) {
    writeFileSync(chartPath, after)
    console.log(`${chartPath}: ${version}`)
  }
}
