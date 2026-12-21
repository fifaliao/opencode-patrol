# AGENTS.md — opencode-patrol

`opencode-patrol` is an **OpenCode skill**, not an application: it patrols local/remote opencode sessions and auto-resumes interrupted tasks. The installed copy is a **junction** to this repo (`~/.config/opencode/skills/opencode-patrol` → here), so edits take effect immediately — no rebuild/sync step.

Start with `SKILL.md` (the skill manifest + authoritative user guide). `references/recovery-protocol.md` has the recovery/429 rules; `references/changelog.md` is the evolution log.

## Layout

- `scripts/patrol.py` — main entrypoint (zero third-party deps, stdlib only).
- `scripts/opencode_client.py` — zero-dep HTTP client; `scripts/local_db.py` — read-only SQLite backend; `scripts/workbuddy.py` — workbuddy ledger discovery (read-only).
- `tests/test_patrol.py` — full offline suite with a built-in mock opencode HTTP server + temp SQLite.

## Commands

- **Run all tests**: `python tests/test_patrol.py` from the repo root (exit code 0 = all pass). The suite boots its own mock server in `main()` and uses hand-rolled `check()` — run it this way, **not** via `pytest`.
- **Read-only patrol**: `python scripts/patrol.py --inspect [--json]`
- **Resume dry-run** (read-only): `python scripts/patrol.py --resume --dry-run --explain --client local --limit 40`
- **Real resume**: `python scripts/patrol.py --patrol` — **sends real resume prompts**; needs explicit confirmation.
- **Self-check**: `python scripts/patrol.py --check-config`; automation spec: `python scripts/patrol.py --print-automation`.

## Non-obvious constraints

- **Real config + credentials never go into the repo**: the shared one lives **outside** the repo at `~/.config/opencode-patrol/config.json`, and the project-level one `<project>/.opencode-patrol/config.json` is covered by `.gitignore` (`.opencode-patrol/`, `model_cooldowns.json`, `recovery_journal.json` are all ignored). `config.example.json` is an in-repo template using only `${ENV}` / `<请填写>` placeholders — safe to commit. Never commit a real `config.json`. When adding a config knob, keep `config.example.json`, `patrol.build_default_config()` defaults, and SKILL.md docs in sync.
- **Live nodes are real** (local + 5 remote). Only `--patrol` / `--resume` send prompts; `--inspect` and `--resume --dry-run` are read-only. Never run a real resume casually.
- **`patrol.resume_budget_secs` (default 300s) is a WHOLE-round budget** across all nodes (enumeration + recovery), enforced globally; `patrol.per_node_budget_secs` divides it per node (default = budget ÷ node count, floor 30s). Do **not** revert to a per-node budget — that let one node's session volume stall a whole round and caused a 9-minute automation timeout.
- **Node HTTP timeouts are bounded**: `nodes[].http_timeout` / `nodes[].short_timeout` (defaults 15s/6s). Keep them tight; the old 60s default let one dead/redirecting node eat ~60s per request and stall a whole round.
- **Transport-timeout sessions cannot be fixed in place**: in-place resume re-sends to the **same** session, which keeps its stored model — a dead model (e.g. one that always `Timed out waiting for response headers`) loops forever. Escalation is `patrol.transport_stall_attempts_max` (default 3): after that many consecutive transport-timeout in-place resumes, patrol writes a cooldown for the failing model and `_switch_model`s to the fallback chain. The stall guard does **not** catch this case — its `stalled` check needs non-growing message count, but every failed resume *adds* messages.
- **Version + changelog bump in lockstep**: when behavior changes, bump `SKILL.md` front-matter `version` **and** add a top entry to `references/changelog.md`.

## Known state / gotchas

- Test suite is currently **222 pass / 9 fail**. The 9 failures are **pre-existing test drift** — assertions still expect `modelID` keys after `model_to_wire` switched to `id` (commit `9e35af4`), plus a few related model-chain/`available_models` cases. They are not regressions from normal edits; verify before "fixing" them.
- **Windows GBK console**: printing non-ASCII to a redirected stream raises `UnicodeEncodeError`. Set `$env:PYTHONIOENCODING='utf-8'` (or `python -u` + UTF-8 file redirect) when capturing output.
- **Git "dubious ownership"**: this repo's `.git` is owned by `Administrators`; a normal user gets `fatal: detected dubious ownership`. Fix once: `git config --global --add safe.directory E:/wbspace/skills/opencode-patrol`.
