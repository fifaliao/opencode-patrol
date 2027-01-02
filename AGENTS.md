# AGENTS.md — opencode-tdd

`opencode-tdd` is an **OpenCode skill**, not an application: it patrols local/remote opencode sessions and auto-resumes interrupted tasks. The installed copy is a **junction** to this repo (`~/.config/opencode/skills/opencode-tdd` → here), so edits take effect immediately — no rebuild/sync step.

Start with `SKILL.md` (the skill manifest + authoritative user guide). `references/recovery-protocol.md` has the recovery/429 rules; `references/changelog.md` is the evolution log.

## Layout

- `scripts/patrol.py` — main entrypoint (zero third-party deps, stdlib only).
- `scripts/opencode_client.py` — zero-dep HTTP client; `scripts/local_db.py` — read-only SQLite backend; `scripts/workbuddy.py` — workbuddy ledger discovery (read-only).
- `tests/test_patrol.py` — full offline suite with a built-in mock opencode HTTP server + temp SQLite.
- `commands/*.md` — 6 OpenCode slash commands (`/tdd-*`), install to `~/.config/opencode/commands/`.

## Commands

- **Run all tests**: `python tests/test_patrol.py` from repo root (exit code 0 = all pass). The suite boots its own mock server in `main()` and uses hand-rolled `check()` — run it this way, **not** via `pytest`.
- **Read-only patrol**: `python scripts/patrol.py --inspect [--json]`
- **Resume dry-run** (read-only): `python scripts/patrol.py --resume --dry-run --explain --client local --limit 40`
- **Real resume**: `python scripts/patrol.py --patrol` — **sends real resume prompts**; needs explicit confirmation.
- **Self-check**: `python scripts/patrol.py --check-config`; automation spec: `python scripts/patrol.py --print-automation`.
- **Slash commands** (install `commands/*.md` to `~/.config/opencode/commands/`):
  - `/tdd-init` — generate config (shared or project-level)
  - `/tdd-inspect` — read-only patrol with explanation
  - `/tdd-dry-run` — resume rehearsal (read-only)
  - `/tdd-resume` — real resume (with built-in confirmation gate)
  - `/tdd-check` — config/node/role/cooldown self-check
  - `/tdd-automation` — create dual-role cron tasks via automation tool

## Non-obvious constraints

- **Real config + credentials never go into the repo**: the shared one lives **outside** the repo at `~/.config/opencode-tdd/config.json`, and the project-level one `<project>/.opencode-tdd/config.json` is covered by `.gitignore` (`.opencode-tdd/`, `model_cooldowns.json`, `recovery_journal.json` are all ignored). `config.example.json` is an in-repo template using only `${ENV}` / `<请填写>` placeholders — safe to commit. Never commit a real `config.json`. When adding a config knob, keep `config.example.json`, `patrol.build_default_config()` defaults, and SKILL.md docs in sync.
- **Live nodes are real** (local + 5 remote). Only `--patrol` / `--resume` send prompts; `--inspect` and `--resume --dry-run` are read-only. Never run a real resume casually.
- **`patrol.resume_budget_secs` (default 300s) is a WHOLE-round budget** across all nodes (enumeration + recovery), enforced globally; `patrol.per_node_budget_secs` divides it per node (default = budget ÷ node count, floor 30s). Do **not** revert to a per-node budget — that let one node's session volume stall a whole round and caused a 9-minute automation timeout.
- **Node HTTP timeouts are bounded**: `nodes[].http_timeout` / `nodes[].short_timeout` (defaults 15s/6s). Keep them tight; the old 60s default let one dead/redirecting node eat ~60s per request and stall a whole round.
- **Transport-timeout sessions cannot be fixed in place**: in-place resume re-sends to the **same** session, which keeps its stored model — a dead model (e.g. one that always `Timed out waiting for response headers`) loops forever. Escalation is `patrol.transport_stall_attempts_max` (default 3): after that many consecutive transport-timeout in-place resumes, patrol writes a cooldown for the failing model and `_switch_model`s to the fallback chain. The stall guard does **not** catch this case — its `stalled` check needs non-growing message count, but every failed resume *adds* messages.
- **Version + changelog bump in lockstep**: when behavior changes, bump `SKILL.md` front-matter `version` **and** add a top entry to `references/changelog.md`.
- **Config directory renamed** (v1.2.7): `~/.config/opencode-patrol/` → `~/.config/opencode-tdd/`; project dir `.opencode-patrol/` → `.opencode-tdd/`; env var `OPENCODE_PATROL_CONFIG` → `OPENCODE_TDD_CONFIG`. Migration: move files, update `cooldowns_file`/`journal_file` paths in config.
- **Slash commands renamed** (v1.2.7): `/patrol-*` → `/tdd-*`. Re-install `commands/*.md` to `~/.config/opencode/commands/`.

## Known state / gotchas

- Test suite is currently **439 pass / 0 fail** (fully green). The historical 9 drift failures were fixed: 8 asserted the old `modelID` wire key (`model_to_wire` correctly emits `{providerID, id}` — the server's create-session contract), and 1 asserted slot-limited recovery with the default config after `patrol.resume_ignore_concurrency` flipped to `true` (now set to `False` explicitly in `test_e2e_slot_limit` to still exercise slot throttling). The suite grew to 403 checks with the autonomous dispatch-agent capabilities (automation `patrol/push/both` modes, `--push` content verification, `--decompose` + dependency gating, `--self-improve`) and the on-invoke self-upgrade (`self_upgrade` config, `--self-upgrade`/`--no-self-upgrade-check`), to **434** with the requirement intake (group 47: git-commit requirement source, role intake task, artifact import → derived tasks, `run_id`, processed marker, dual role, `test_cases` → test tasks, missing artifact → requeue, disabled opt-out, **requirement directory derived from commit files rather than a fixed `docs/requirements`**) plus `git_commit(paths=...)` multi-path assertions, and to **438** with the zombie-session slot guard (v1.7.1: `occupies_slot` now skips non-terminal sessions that haven't updated within `recent_window_min`, fixing `is_running` returning `True` forever when the API omits `idle`; 4 regression checks), and to **440** with the running-guard (v1.7.2: `handle_session` checks `node.session_status(sid).running` before resuming interrupted/midwork/failed sessions, skipping sessions that are actually still running; added `Node.session_status` + `test_e2e_running_guard_skip`), and to **440** with the pre-push patrol (v1.7.3: `cmd_push` step 5.5 runs `Patroller.run()` before dispatching new tasks, checking completion of dispatched tasks and recovering interrupted/midwork/failed sessions to free slots before dispatching; `--dry-run` skips pre-patrol), and stays **439** with the branch/worktree norm (v1.7.5: `--push` worker contract preamble now includes branch/worktree norms for dev_lead/test_lead; no new test cases, `--push` E2E coverage unchanged).
- **Requirement intake is opt-in (`requirement_source.enabled=false` by default)**: with it off, `--push` never scans git history and behaves exactly as before. Intake also needs `--role` (role-scoped) and skips `--push-file` single-file mode. **`patrol.py` stays zero-LLM** — the intake *session* (dev_lead task split / test_lead scenarios+cases) is an LLM conversation dispatched to a worker node; the script only does deterministic git scanning, task creation, artifact import and dispatch. Artifacts are `{"tasks":[...]}` (dev_lead) / `{"scenarios":[...],"test_cases":[...]}` (test_lead; import reads `test_cases`, `scenarios` is metadata only).
- **Group 47 uses REAL local git** (temp repo, `git init` + local commit, no network / no remote) — unlike groups 43/44, which never run git and inject a `git=` callable instead. `_git_env()` pins `GIT_AUTHOR_*`/`GIT_COMMITTER_*`/dates so it never touches global config and is deterministic. Keep it local-only: a remote would make the offline suite flaky.
- **Group 45's `fake_run` must accept `**kwargs`**: it mocks `task_queue.subprocess.run`, so any new `subprocess.run` kwarg in `run_git` (it now passes `encoding="utf-8", errors="replace"` instead of `text=True` — GBK decoding of Chinese git output would `UnicodeDecodeError` and silently return zero requirement commits on Windows) would otherwise raise `TypeError` and kill the whole suite at shutdown.
- **Intake marker import requires the `--push` `git pull` to have run**: the intake session `git commit`s the artifact and the master node picks it up via `git pull` (step 2) before collecting results (step 5). With `--push-sync none` there is no pull, so on a real multi-node setup the master and worker must share the same repo clone for artifacts to land.
- **Windows GBK console**: printing non-ASCII to a redirected stream raises `UnicodeEncodeError`. Set `$env:PYTHONIOENCODING='utf-8'` (or `python -u` + UTF-8 file redirect) when capturing output.
- **Self-upgrade is skipped in tests**: `tests/test_patrol.py` sets `OPENCODE_TDD_SKIP_SELF_UPGRADE=1` at import, and only group 43/44 clear it temporarily — they call `_self_upgrade_on_invoke` / `cmd_self_upgrade` **directly** with an injected `git=` callable (never real git). Do not remove the guard, or the offline suite would `git fetch` the real skill repo. `task_queue.run_git` gained a `timeout=None` kwarg (default = unchanged behaviour) used only by the self-upgrade path.
- **Git "dubious ownership"**: this repo's `.git` is owned by `Administrators`; a normal user gets `fatal: detected dubious ownership`. Fix once: `git config --global --add safe.directory E:/wbspace/skills/opencode-patrol`.
- **Rune web shell**: local node with `base_url` pointing to Rune web returns HTML, not JSON. Patrol still works via SQLite; **recovery degrades to read-only report**. To enable local recovery, run `opencode serve --hostname 127.0.0.1 --port <port> --cors` and point `base_url` to that port.
- **workbuddy_stages filter excludes plain 429/midwork sessions**: if roles enable `workbuddy_stages`, sessions without workbuddy metadata (`tdd_stage=""`) are excluded from **both** roles. Cover them with a separate `--patrol --no-workbuddy` round (deduped by journal + `↻resume:` prefix + recent-window guard).
- **Child session succeeded → parent marked done**: parent sessions with a child `succeeded`/`completed` are classified `done` and skipped, based on DB facts (not journal). `--force` / `--reset-journal` do **not** override this — recovering an already-completed task is meaningless.

## Testing

```bash
cd e:\wbspace\skills\opencode-patrol
python tests/test_patrol.py
```

- Zero deps, fully offline (mock HTTP server + temp SQLite).
- Run via `python tests/test_patrol.py` (not pytest) — the script has its own `main()` and `check()` harness.
- Current baseline: **439 pass / 0 fail** (fully green; see "Known state" for what each growth wave added).

## References

- `SKILL.md` — authoritative user guide, command reference, config schema
- `references/recovery-protocol.md` — session classification, error taxonomy, cooldown ledger, 429 decision tree, switch mechanics
- `references/changelog.md` — versioned evolution log with rationale
- `config.example.json` — machine-level config template (placeholders only)
- `commands/*.md` — slash command sources (install to `~/.config/opencode/commands/`)