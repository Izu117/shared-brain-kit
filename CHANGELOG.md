# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] - 2027-01-01

### Added

- `brain check` validates files or stdin without writing, with `--against` and
  `--against-head` gate comparison, stable diagnostic codes, and exit codes
  0, 1, and 2.
- `brain verify --json` returns `brain.diagnostics/v1` findings and keeps the
  earlier `errors` strings.
- `brain mcp`, a stdio MCP server for protocol `2026-07-28`, `2025-11-25`, and
  `2025-06-18`. It is read-only unless started with `--allow-write`, and it
  cannot replace or clear gates.
- pre-commit hooks `brain-check` and `brain-gate-guard`.
- `doctor --emit-config` targets `agents-md`, `windsurf`, `copilot`,
  `mcp-claude`, `mcp-cursor`, `mcp-codex`, `mcp-vscode`, and `mcp-zed`.
- A `shared-brain-kit` command as an alias for `brain`.
- The Keystone logo, favicon, and social preview.

### Changed

- Privacy detection is narrower, to stop false positives that would have
  blocked commits. Token prefixes must start a token, so names such as
  `task-manager` or `risk-assessment` pass. `npm_` requires 36 characters.
  `Basic` and `Bearer` require a credential-like value of at least 8
  characters, so phrases such as "Basic support" or "bearer tokens" pass.
  Short or unusual values after those words are no longer detected.
- `brain.toml` now rejects unknown keys under `[privacy]`, `[skills]`, and
  `[profiles]`.
- Packaging uses an SPDX license expression (PEP 639) and reads the version
  from `shared_brain.__version__`.

### Fixed

- Handoff headings are read correctly, including Vietnamese and descriptive
  labels, and a project titled like a section no longer captures the body.
- A malformed handoff header reports an error for that project and no longer
  stops `status` for the others.
- Unregistered linked Git worktrees resolve to their project with the
  strictest access.
- Truncated context keeps identity, digest, and a notice within the byte
  budget.
- Files that change during a read are rejected, and lock cleanup no longer
  masks the original error.
- A failed `sync` rollback keeps its recovery directory, and ownership
  manifests are validated before any change.
- Checkpoint entries reject Unicode line and paragraph separators.

## [0.2.0] - 2026-12-13

### Added

- Gate preservation: a checkpoint that drops or changes a gate is rejected
  unless `--replace-gates` or `--clear-gates` is given.
- `doctor` runs a local hook round trip and reports `hook-verified`.
- A cross-agent relay demo with demo media.
- An installed-package smoke test in CI.

## [0.1.0] - 2026-12-12

### Added

- The `brain` CLI: `init`, `add`, `context`, `resume`, `checkpoint`, `status`,
  `verify`, `doctor`, and `sync`.
- Bounded Markdown handoffs checked against Git, with privacy rules.
- The `resume` and `compact-all` skills.

[0.3.0]: https://github.com/Izu117/shared-brain-kit/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Izu117/shared-brain-kit/releases/tag/v0.2.0
[0.1.0]: https://github.com/Izu117/shared-brain-kit/commit/475723d
