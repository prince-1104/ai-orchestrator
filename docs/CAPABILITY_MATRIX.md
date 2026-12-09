# Actual provider capability matrix

Observed on **2026-12-09**, Windows 11, from the installed CLIs (not documentation or memory).
"Evidence" names the command whose output established the fact. Re-generate with
`python -m orchestrator providers` / `doctor` / `models`.

| Capability | Claude Code | Cursor Agent CLI | Antigravity CLI |
|---|---|---|---|
| Version | 2.1.337 | 2026.12.04-3564be9 | 1.5.27 |
| PATH entry | `npm\claude.cmd` (shim) | `cursor-agent\agent.cmd` (shim → PowerShell → node) | `agy\bin\agy.exe` |
| Resolved by harness to | native `claude.exe` | `versions\2026.12.04-3564be9\node.exe index.js` | native `agy.exe` |
| Auth status command | `claude auth status` (JSON) | `agent status --format json` | none (inferred from `agy usage --json`) |
| Authenticated | yes — `claude.ai`, plan `pro` **(only with `ANTHROPIC_API_KEY` stripped; see report)** | yes | yes (usage call succeeds) |
| Subscription evidence | `subscriptionType: pro` | `agent about --format json` → `subscriptionTier: Pro`; `agent bedrock status` → `Enabled: no` | weekly + 5-hour quota buckets for "Gemini Models" |
| Harness billing verdict | `subscription` (sanitised env) | `subscription` | `subscription` |
| Headless mode | `-p/--print` | `-p/--print` | `-p/--print <prompt>` (string flag) |
| Structured output | `--output-format text\|json\|stream-json`, `--json-schema` | `--output-format text\|json\|stream-json` | `--output-format text\|json\|stream-json`, `--json-schema` |
| Execution/permission modes | `--permission-mode acceptEdits\|auto\|bypassPermissions\|manual\|dontAsk\|plan` | `--mode plan\|ask` | `--mode accept-edits\|auto\|plan` (unknown values only warn) |
| Mode used by harness | `plan` + `--tools Read,Grep,Glob` | `ask` | `plan` |
| Bypass flags present (all **forbidden** by harness) | `--dangerously-skip-permissions`, `--allow-dangerously-skip-permissions`, `bypassPermissions` | `-f/--force`, `--yolo`, `--approve-mcps`, `--auto-review`, `--sandbox disabled` | `--dangerously-skip-permissions`, `--mode auto/accept-edits` |
| Billing-redirect flags (forbidden) | `--betas`, `--max-budget-usd` (API-key only) | `--api-key`, `-e/--endpoint`, `-H/--header`, `bedrock` mode | — (env vars stripped) |
| Model listing | **none** (help quotes aliases `fable`, `opus`, `sonnet`; unverified) | `agent models` — 350 ids | `agy models` — 4 ids (`gemini-4-hydrogen-{low,medium,high,xhigh}`) |
| Effort control | `--effort low\|medium\|high\|xhigh\|max` | none (encoded in model id, e.g. `*-high`) | `--effort none\|low\|medium\|high\|xhigh\|max` |
| Inner timeout | — | — | `--print-timeout` |
| Usage / quota command | none non-interactive → **unknown** | none → **unknown** | `agy usage --json` → remaining fraction + reset time per bucket |
| Tokens in execution JSON | not observed (headless not run) | **yes** — reported in live run | **yes** — reported in live run |
| Actual model in execution JSON | not observed | **not reported** (`model`/`model_id` absent) → `unknown` | **not reported** (`model` absent) → `unknown` |
| Native subagents | yes (`--agents`, Agent tool) | — | `agy agents` subcommand (listed none) |
| Live smoke test | **not run** (headless disabled by policy) | **PASS** — task `task-20261209T194638-84d05d34c563`, 37.2 s, 10 177 in / 111 out tokens, nonce echoed, workspace unchanged | **PASS** — task `task-20261209T194728-c3e59b4ba61e`, 17.2 s, 13 488 in / 344 out tokens, nonce echoed, workspace unchanged |

## Observed CLI quirks that shaped the design

1. **`agy --mode <invalid>`** prints only a warning and starts an interactive session
   (it hung until killed). The harness never forwards user-supplied modes.
2. **`agent bedrock status`** prints its report and then did not exit within 60 s in an
   interactive shell. The harness bounds it (15 s) and parses the partial output.
   (Under the harness's non-TTY execution it exited normally in later runs.)
3. **`agent.cmd`** → `powershell -File cursor-agent.ps1 %*`: arguments traverse both
   `cmd.exe` and PowerShell. The harness bypasses both by launching `node.exe index.js`.
4. **`agent models`** labels contain zero-width characters (U+200B); stripped when parsing.
5. **`agy usage --json`** reports `usage.input_tokens = 0` etc. for the usage command
   itself; the harness treats all-zero token blocks as "not reported".
