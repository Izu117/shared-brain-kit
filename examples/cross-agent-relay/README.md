# Cross-Agent Relay (< 5 minutes)

Run from the kit checkout with Python 3.11+ and Git on PATH. On Windows,
replace `python3` with `py -3`.

```sh
python3 -I -B -X utf8 examples/cross-agent-relay/relay_demo.py
```

The script plays the three hosts using the real CLI and JSON over stdin.
It creates a temporary Brain and mapped workspace for `Migration`, then
removes both. It never launches an agent or edits host configuration.

1. **Claude Code** reads `hookSpecificOutput.additionalContext` from
   `SessionStart` and checkpoints **Owner approval required before production migration**.
2. **Codex CLI** reads the same project and gate through `SessionStart`.
   Omitting the gate fails and leaves the file byte-for-byte unchanged.
   Codex repeats the gate and records that check using a 12-character
   SHA-256 prefix with `--if-match` (12–64 hex characters allowed).
   Explicit changes require `--replace-gates` or `--clear-gates`.
3. **Antigravity / Gemini** reads the untrusted-data warning, gate and
   evidence in `injectSteps[0].systemMessage.systemMessage` at
   `invocationNum=0`. At `invocationNum=2`, the response is `{"injectSteps": []}`.
   The demo checks the resume pack against the final handoff hash.

| Measured output | UTF-8 bytes / cap | Gate |
| --- | ---: | --- |
| Claude context | 89 / 1,024 | Before first checkpoint |
| Codex context | 158 / 1,024 | Preserved |
| Antigravity context | 203 / 1,024 | Preserved |
| Resume | 308 / 1,536 | Preserved |
| Handoff (21 / 60 lines) | 322 / 4,096 | Preserved |

Context budgets count snapshot text, excluding JSON and the warning.
`brain doctor --agent NAME --json` must return `hook-verified` for each
adapter after a local dry run. `configured` means only configuration was
checked. `failed` signals a configuration or hook failure. Host installation
is outside this test.
