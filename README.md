# GitHub Actions Collection

A collection of reusable composite GitHub Actions and workflows for CI/CD pipelines.

## Composite Actions

### `cargo-clippy`
Runs `cargo clippy` with JSON message formatting, SARIF conversion via `clippy-sarif` / `sarif-fmt`, uploads the results to GitHub Code Scanning (SARIF), and optionally fails the job when clippy exits non-zero.

> **Note**: If `upload-sarif` is enabled (default `true`), the workflow calling this action requires the `security-events: write` permission.

```yaml
jobs:
  clippy:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      security-events: write
    steps:
      - uses: actions/checkout@v4
      - name: Run Cargo Clippy
        uses: LittleTealeaf/github-actions/cargo-clippy@v1
        with:
          toolchain: 'stable'
          cache-key: 'clippy'
          args: '--all --no-deps --all-features'
          clippy-args: '-W clippy::todo'
          fail-on-error: 'false' # set to 'true' to fail the job after uploading SARIF
```

### `cargo-test-coverage`
Runs `cargo llvm-cov test` (or `cargo llvm-cov nextest`), exports an LCOV coverage report, uploads the coverage artifact, writes a coverage summary to the GitHub Actions Job Summary, caches branch baselines via `actions/cache`, and posts or updates a sticky PR coverage comment highlighting changed files and patch coverage. Supports specifying packages, workspaces, features, line-coverage thresholds, and optional built-in Rust toolchain setup.

> **Note**: When `comment-on-pr` is enabled (default `true`), the job requires `pull-requests: write`.

```yaml
jobs:
  test-coverage:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
      - name: Run Cargo Test Coverage
        uses: LittleTealeaf/github-actions/cargo-test-coverage@v1
        with:
          setup-rust: 'true' # set to 'false' (default) if you already ran setup-rust-toolchain
          toolchain: 'stable'
          cache-key: 'coverage'
          use-nextest: 'false' # set to 'true' to run via cargo-nextest
          workspaces: '' # space-separated packages, or 'true' for --workspace
          features: '' # feature list, or 'all' for --all-features
          all-targets: 'false'
          no-fail-fast: 'true'
          fail-under-lines: '' # optional minimum line coverage percentage (e.g. '80')
          output-path: 'lcov.info'
          artifact-name: 'lcov' # set to '' to disable upload
          summary: 'true'
          comment-on-pr: 'true'
          comment-files: 'changed' # 'changed' (default), 'changed-only', 'all', or 'summary'
```

### `cargo-doc-pages`
Builds Rust documentation (`cargo doc`), generates a root redirect `index.html` to the crate docs, sets up `.nojekyll`, packages the documentation, and optionally deploys it to GitHub Pages. Can also be used as a strict CI docs check with `deny-warnings: 'true'` and `deploy: 'false'`.

> **Note**: When `deploy: 'true'`, the calling workflow requires `pages: write`, `id-token: write`, and a `pages` concurrency group.

```yaml
jobs:
  docs:
    runs-on: ubuntu-latest
    environment:
      name: github-pages
      url: ${{ steps.deploy-docs.outputs.page-url }}
    permissions:
      contents: read
      pages: write
      id-token: write
    steps:
      - uses: actions/checkout@v4
      - name: Build & Deploy Docs
        id: deploy-docs
        uses: LittleTealeaf/github-actions/cargo-doc-pages@v1
        with:
          crate-name: '' # optional: auto-detected from Cargo.toml if omitted
          toolchain: 'stable'
          cache-key: 'docs'
          args: '--no-deps --all-features --workspace'
          deny-warnings: 'false' # set to 'true' to pass -D warnings in RUSTDOCFLAGS
          rustdocflags: ''
          deploy: 'true'
```

### `cargo-semver-checks`
Runs `cargo-semver-checks check-release` against a git baseline (automatically defaulting to `origin/${{ github.base_ref }}` on pull requests) or crates.io, and writes a formatted report to the GitHub Actions Job Summary.

> **Note**: Ensure `actions/checkout` uses `fetch-depth: 0` when comparing against a git revision.

```yaml
jobs:
  semver-checks:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - name: Run SemVer Checks
        uses: LittleTealeaf/github-actions/cargo-semver-checks@v1
        with:
          package: 'my-crate'
          all-features: 'true'
          summary-title: 'SemVer Compatibility Check (Advisory)'
```

### `cargo-bench`
Runs Rust benchmarks via `cargo bench`, writes the output to the GitHub Actions Job Summary, and optionally uploads `target/criterion` as an artifact. Supports `smoke-test: 'true'` (`-- --test`) for fast CI compile/smoke checks.

```yaml
jobs:
  bench:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Run Benchmarks
        uses: LittleTealeaf/github-actions/cargo-bench@v1
        with:
          bench: 'my_bench'
          bench-args: '--warm-up-time 1 --measurement-time 2'
          smoke-test: 'false' # set to 'true' in CI for compile & smoke check
          artifact-name: 'criterion-report'
```

### `cargo-gungraun`
All-in-one deterministic instruction-counting benchmark action powered by [Gungraun](https://github.com/gungraun/gungraun) (Valgrind/Callgrind). Installs Rust, Valgrind, and `gungraun-runner`, runs benchmarks with `--save-summary=json`, caches branch baselines (and PR fallback base runs) via `actions/cache`, falls back to checking out and running the base branch locally on PRs when no cache exists (skipping comparison cleanly if the base branch cannot be benchmarked), writes a Job Summary, and posts a simple sticky PR comparison comment.

> **Note**: When `comment-on-pr` is enabled (default `true`), the job requires `pull-requests: write`.

```yaml
jobs:
  bench:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
      - name: Run Gungraun Benchmarks
        uses: LittleTealeaf/github-actions/cargo-gungraun@v1
        with:
          bench: 'my_bench'
          threshold: '0.5'
```

### `cargo-binary-size`
All-in-one Cargo binary size tracker. Sets up Rust, runs one or more `cargo build` invocations (auto-discovering all built `bin` and executable `example` targets from Cargo's JSON output), caches branch baselines (and PR fallback base builds) via `actions/cache`, falls back to checking out and building the base branch locally on PRs when no cache exists, writes a Job Summary, and posts a simple sticky PR comparison comment.

`cargo-args` accepts either a single argument line (default `--release --all`) or multiple newline-separated invocations (ignoring blank lines and `#` comments) to build binaries and examples with isolated feature sets while aggregating them into a single baseline and PR comment table.

> **Note**: When `comment-on-pr` is enabled (default `true`), the job requires `pull-requests: write`.

```yaml
jobs:
  binary-size:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
      - name: Track Cargo Binary Sizes
        uses: LittleTealeaf/github-actions/cargo-binary-size@v1
        with:
          # Single invocation:
          # cargo-args: '--release --all'
          # Or multiple isolated invocations (blank lines and # comments are ignored):
          cargo-args: |
            # Release binaries without dev-dependency feature unification
            --release -p my-app
            # Example binaries built separately
            --release -p my-core --examples
          target-label: 'linux-x86_64'
```

### `binary-size`
Language-agnostic release binary size tracker. Measures one or more built binaries (supporting explicit paths, glob patterns including `**`, and optional `name=path` labels), caches the default branch baseline via `actions/cache`, writes a size table to the Job Summary, and posts or updates a sticky PR comment with per-binary and total byte/KB/% deltas.

> **Note**: When `comment-on-pr` is enabled (default `true`), the job requires `pull-requests: write`.

```yaml
jobs:
  binary-size:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
      - run: cargo build --release --workspace
      - name: Track Binary Sizes
        uses: LittleTealeaf/github-actions/binary-size@v1
        with:
          # Single file or glob:
          # binary-path: 'target/release/my-app'
          # Or multiple files / globs / custom labels:
          binary-paths: |
            cli=target/release/my-cli
            target/release/my-daemon
            dist/**/*.wasm
          target-label: 'linux-x86_64'
          default-branch: 'main'
```

### `uv-test-coverage`
Runs pytest with code coverage via `uv`, exports an LCOV coverage report, uploads the coverage artifact, writes a coverage summary to the GitHub Actions Job Summary, caches branch baselines via `actions/cache`, and posts or updates a sticky PR coverage comment highlighting changed files and patch coverage.

> **Note**: When `comment-on-pr` is enabled (default `true`), the job requires `pull-requests: write`.

```yaml
jobs:
  test-coverage:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: actions/checkout@v4
      - name: Run UV Test Coverage
        uses: LittleTealeaf/github-actions/uv-test-coverage@v1
        with:
          python-version: '3.12'
          uv-version: 'latest'
          working-directory: '.'
          args: '' # optional extra pytest arguments, e.g. "-v" or "--cov-fail-under=80"
          output-path: 'lcov.info'
          artifact-name: 'lcov' # set to '' to disable upload
          summary: 'true'
          comment-on-pr: 'true'
          comment-files: 'changed' # 'changed' (default), 'changed-only', 'all', or 'summary'
```

### `release-please`
Wraps `googleapis/release-please-action`, optionally syncs tracked lockfiles (`Cargo.lock`, `uv.lock`, `package-lock.json`) on release PRs before enabling auto-merge, and idempotently enables auto-merge on created or updated release PRs (`autoMergeRequest != null` is checked before calling `gh pr merge --auto`).

- **Inputs**: `token` (default `${{ github.token }}`), `config-file` (default `.github/release-config.json`), `manifest-file` (default `.github/release-manifest.json`), `target-branch` (default `''`), `auto-merge` (default `'true'`), `merge-method` (default `'squash'`, validated against `squash|merge|rebase`), `sync-lockfiles` (default `''`; accepts `'auto'`/`'all'`, `'false'`/`'none'`, or comma-separated ecosystems from `cargo`, `uv`, `npm`), `sync-cargo-lock` (default `'false'`, shorthand for `cargo`), and `sync-uv-lock` (default `'false'`, shorthand for `uv`).
- **Lockfile ecosystems**:
  - `cargo`: runs `cargo update --workspace` when a release PR modifies `Cargo.toml` in a workspace tracking `Cargo.lock`.
  - `uv`: runs `uv lock` when a release PR modifies `pyproject.toml` in a workspace tracking `uv.lock`.
  - `npm`: runs `npm install --package-lock-only --ignore-scripts` when a release PR modifies `package.json` in a workspace tracking `package-lock.json`.
  - Only already-tracked lockfiles are updated (missing/untracked lockfiles are never created), and the required toolchain (`cargo`, `uv`, or `node`) is installed on demand only when a release PR needs it.
- **Outputs**: `releases_created`, `tag_name`, `prs_created`, `pr`, `prs`, `paths_released`, and `outputs_json` (`toJSON` of all `release-please` step outputs, allowing multi-package workspaces to read per-component keys such as `app--release_created` and `app--tag_name`).

> **Note**: The calling job requires `contents: write` and `pull-requests: write`. Passing `secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN` is recommended so release PRs and lockfile sync commits trigger CI checks required by auto-merge.

Single-package Rust or Python (`uv`) examples:

```yaml
jobs:
  release-please:
    runs-on: ubuntu-latest
    permissions:
      contents: write
      pull-requests: write
    outputs:
      releases_created: ${{ steps.release.outputs.releases_created }}
      tag_name: ${{ steps.release.outputs.tag_name }}
    steps:
      - name: Run Release Please
        id: release
        uses: LittleTealeaf/github-actions/release-please@v1
        with:
          token: ${{ secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN }}
          config-file: '.github/release-config.json'
          manifest-file: '.github/release-manifest.json'
          auto-merge: 'true'
          merge-method: 'squash'
          sync-cargo-lock: 'true' # or sync-uv-lock: 'true', or sync-lockfiles: 'auto'
```

Python `uv` or polyglot monorepo example (`sync-lockfiles: 'auto'`):

```yaml
jobs:
  release-please:
    runs-on: ubuntu-latest
    permissions:
      contents: write
      pull-requests: write
    steps:
      - name: Run Release Please
        uses: LittleTealeaf/github-actions/release-please@v1
        with:
          token: ${{ secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN }}
          sync-lockfiles: 'auto' # syncs whichever of Cargo.lock, uv.lock, package-lock.json exist
```

Multi-package workspace example (reading per-component outputs from `outputs_json`):

```yaml
jobs:
  release-please:
    runs-on: ubuntu-latest
    permissions:
      contents: write
      pull-requests: write
    outputs:
      app_release_created: ${{ fromJSON(steps.release.outputs.outputs_json)['app--release_created'] }}
      app_tag_name: ${{ fromJSON(steps.release.outputs.outputs_json)['app--tag_name'] }}
    steps:
      - name: Run Release Please
        id: release
        uses: LittleTealeaf/github-actions/release-please@v1
        with:
          token: ${{ secrets.RELEASE_PLEASE_TOKEN || secrets.GITHUB_TOKEN }}
          sync-cargo-lock: 'true'
```

---

## Reusable Workflows

### `pr-lint.yml`
Validates that pull request titles follow Conventional Commits using `amannn/action-semantic-pull-request`.

```yaml
name: PR Title
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]

jobs:
  pr-lint:
    permissions:
      pull-requests: read
    uses: LittleTealeaf/github-actions/.github/workflows/pr-lint.yml@v1
```

### `dependabot-auto-merge.yml`
Automatically enables auto-merge on Dependabot PRs for `semver-patch` and `semver-minor` updates (and optionally `semver-major` via `allow-major: true`), checking `autoMergeRequest != null` beforehand so re-runs are idempotent.

- **Cargo git-tag reclassification**: When `dependabot/fetch-metadata` reports a 40-character git SHA in `newVersion` (which occurs for Cargo `git` + `tag` dependencies), the workflow fetches the verified Dependabot commit message via `gh api` (`pulls/<n>/commits?per_page=1`), extracts the real semver tags, and recomputes the effective update type.
- **Fast path & fail-closed guarantees**: Non-SHA dependency updates skip the extra `gh api` call entirely. Major (unless `allow-major: true`), prerelease, downgrade, and non-semver updates always fail closed without enabling auto-merge.

```yaml
name: Dependabot Auto-Merge
on:
  pull_request_target: {}

jobs:
  auto-merge:
    permissions:
      contents: write
      pull-requests: write
    uses: LittleTealeaf/github-actions/.github/workflows/dependabot-auto-merge.yml@v1
    with:
      merge-method: 'squash'
      allow-major: false
```

### `rust-security.yml`
Runs `cargo-audit` (creating GitHub issues on `main`/`master` pushes and scheduled runs) and `cargo-deny`.

```yaml
name: Security
on:
  schedule:
    - cron: '0 8 * * 1'
  push:
    branches: ['main']
    paths: ['Cargo.toml', '**/Cargo.toml', 'Cargo.lock', 'deny.toml']
  pull_request:
    branches: ['main']
    paths: ['Cargo.toml', '**/Cargo.toml', 'Cargo.lock', 'deny.toml']
  workflow_dispatch:

jobs:
  security:
    permissions:
      contents: read
      issues: write
    uses: LittleTealeaf/github-actions/.github/workflows/rust-security.yml@v1
```

### `rust-release-artifacts.yml`
Builds cross-platform Rust release binaries (defaulting to Linux `x86_64`, Windows `x86_64`, and macOS `aarch64`), packages `.zip` archives with per-file `.sha256` checksums, generates SLSA build provenance attestations, writes a combined `SHA256SUMS.txt` + size summary, and uploads assets to the GitHub Release.

```yaml
jobs:
  release-artifacts:
    permissions:
      contents: write
      id-token: write
      attestations: write
    uses: LittleTealeaf/github-actions/.github/workflows/rust-release-artifacts.yml@v1
    with:
      tag: v1.0.0
      package: my-app
      binary-name: my-app
      upload: true
```

---

## Automated Releases

This repository includes an automated SemVer release workflow ([`.github/workflows/release.yml`](file:///.github/workflows/release.yml)). On push to `main`, it:
1. Runs the test suite across all actions and helper scripts.
2. Analyzes conventional commits since the previous git tag.
3. Automatically increments the semantic version (`major` for breaking changes, `minor` for `feat:`, `patch` for `fix:`/chores).
4. Generates a categorized markdown changelog, tags the commit, updates the floating major version tag (e.g. `v1`), and publishes a GitHub Release.

---

## License
MIT
