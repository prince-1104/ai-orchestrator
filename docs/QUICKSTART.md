# Quick start: everyday development

You give Claude one requirement. It plans the work, picks the models, sends bounded parts to Cursor and Antigravity,
reviews and tests the results, and reports. You don't choose models, effort, quota or skills, and you don't carry
context between agents.

All commands run in PowerShell from `C:\Users\hp\ai-orchestrator`. Commands that grant authority ask you to type a
confirmation; Claude can never run them itself.

## Once per machine (done)
MCP server registered at user scope, `orchestrate` skill installed, engineering skills and global rules in
`~/.claude/`, Claude-Mem installed. After updating the repo's skill, run `.\scripts\install-skill.ps1 -Apply`.

## Once per project
1. Allowlist the repository:
   `.venv-mcp\Scripts\python.exe -m orchestrator mcp-auth allow-workspace C:\path\to\repo`
2. Add a verification profile for its tests to `config\verification.local.json` (same shape as `canary-unit`):
   the command Claude's workers must pass, e.g. `["{python}", "-m", "pytest", "-q"]` or `["npm", "test"]`.
3. Commit everything, so workers start from a clean base. `.ai/` is created on first use; commit it too
   (`TASKS.json` is git-ignored).

## Every session
```powershell
.\scripts\start-autonomous.ps1 -Repo C:\path\to\repo -Minutes 90 -Providers cursor,antigravity `
    -Budget 6 -Concurrency 2 -AllowPaths 'src/**','tests/**' -Profiles my-profile -DevBranch ai-dev/my-feature
```
The launcher strips any `ANTHROPIC_*` key from the environment (so Claude runs on your Pro subscription), checks
the login, grants one time-limited session, opens Claude in the repository, and revokes the session when you exit.

Then type the requirement, for example: *"Add a bookings API with validation and a page that lists them."*

For questions, reviews or investigation without code changes, use `-AnalysisOnly` instead of the writing options.

## What happens
- Trivial work and critical judgement (architecture, security): Claude does it itself.
- Routine and moderate work: split into tasks with their own files and tests, sent to the eligible model with the
  most suitable capability at the lowest sufficient tier; up to two at once, each in its own Git worktree.
- Each result is checked mechanically (allowed paths, tests) and then by Claude reading the diff. One automatic
  correction is allowed after a test failure.
- Verified results are merged into your `ai-dev/...` branch; findings go into `.ai/` for later sessions.
- Nothing is merged into `main` or pushed. You review `ai-dev/my-feature` and merge it yourself.

## When Claude will ask you
Only for: authorization (a session or path you didn't grant), logins, billing controls, quota evidence the tools
can't read (Cursor usage: `quota set ...`), or a product decision that changes what gets built.
