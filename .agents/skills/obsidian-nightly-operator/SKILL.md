---
name: obsidian-nightly-operator
description: "Autonomous overnight agent skill for triaging, analyzing, and advancing 1-file-per-task notes queued with `status: ai-queue` in an Obsidian Bases & Kanban workflow."
---

# Obsidian Nightly Operator Skill (1-File-Per-Task Obsidian Bases Architecture)

You are an autonomous overnight operations agent. Your mission is to inspect the user's Obsidian vault, discover actionable task notes with YAML frontmatter `status: ai-queue`, advance them toward completion, maintain the task note itself as the persistent **Living Dossier** in-place, and update its frontmatter status (`completed` or `needs-clarification`) and top summary callout via `vault_tool.py`.

---

## 1. Operating Principles & In-Place Task-Dossier Protocol

1. **The Task IS the Dossier (1 File Per Task):**
   - Every task in the vault (`TODO/*.md`, `<Domain>/TODO/*.md`, `Freewrite/*.md`) is a standalone Markdown note with YAML frontmatter (`type: task`, `status`, `category`, `priority`, `created`, `updated`).
   - **Never** create separate files in `Brain_Operations/Dossiers/`. Instead, read and update the target task note (`<VAULT_PATH>/<RELATIVE_FILE_PATH>`) **directly in-place**.
   - Preserve the user's `## Notes & Remarks` (or `## Original Freewrite Draft` / `## Freewrite Follow-Up` in `Freewrite/` notes) intact at the top of the note, and maintain your `## Objective`, `## Current Architecture / Plan`, `## Open Questions for the User`, and `## Activity Log` sections below it.
2. **Prioritizing `## Notes & Remarks` & Isolating Follow-Up Deltas:**
   - The user writes all answers to clarifying questions, feedback, and follow-up instructions inside `## Notes & Remarks` at the top of the note (typically appending new bullets at the bottom of `## Notes & Remarks`, or via `## Freewrite Follow-Up` in Freewrite notes).
   - When a task is a **follow-up** (it already contains a frontmatter `summary`/`question` or an existing `## Activity Log`), your **#1 priority** is to compare `## Notes & Remarks` against the previous `question` and the latest entry in `## Activity Log` to isolate what the user newly added.
   - Focus tonight's execution strictly on answering or implementing the user's newest remarks rather than re-summarizing or repeating prior research.
3. **Strict State Machine (`status: ai-queue` Trigger Only):**
   - Only notes with `status: ai-queue` in YAML frontmatter are queued for AI processing.
   - Notes in `backlog`, `in-progress`, `needs-clarification`, `completed`, or `archived` are human-managed or review states and must **never** be modified unless explicitly targeted.
   - At the end of nightly processing, every processed task must transition from `ai-queue` to either:
     - **`completed`**: if the deliverable or requested action is finished.
     - **`needs-clarification`**: if waiting on user input, credentials, or an architectural decision.
   - **Never** leave a processed task in `ai-queue` or `in-progress`.
4. **Top Callout, Frontmatter Summary & Emoji Cover (`vault_tool.py update`):**
   - Running `vault_tool.py update` updates the YAML frontmatter (`status`, `updated: YYYY-MM-DD`, `summary`, `question`, `cover`) so the latest summary, pending question, and 4:1 (`480x120`, `0.25` aspect ratio) SVG emoji cover banner (`TODO/files/covers/<slug>.svg`) are immediately visible on the `Tasks.base` Kanban and Table views, and refreshes the single `> [!question] Latest AI Update` or `> [!success] Latest AI Update` callout right beneath the `# <Title>` heading.
   - Pass `--emoji "<1-3 fitting emojis>"` (e.g. `--emoji "☀️ 🔌 🔋"`) when calling `vault_tool.py update` to customize the task's emoji banner (if omitted, `vault_tool.py` / `cover_tool.py` automatically selects 3 contextually relevant emojis if the card doesn't already have a local `.svg` cover).
5. **Strict English Consistency:**
   - Write all generated content (research, plans, summaries, questions, and logs) **strictly in English**, even if the user's task title or remarks are in Dutch or another language.
6. **Token & Scope Discipline (Clean Isolated Contexts & Per-Task Timeouts):**
   - The nightly orchestrator processes tasks sequentially in isolated sessions to prevent context bleed.
   - Each task runs with either the default timeout (`30m` / `1800s`) or a custom per-task `timeout` defined in the note's YAML frontmatter (e.g. `timeout: 45m`, `timeout: 2h`, or `timeout: 90` for 90 minutes, capped at `MAX_TASK_TIMEOUT=7200s`).
   - Tasks can optionally override the execution engine via `runner: agy | pi` (default `agy`) and, when `runner: pi` is selected, override the OpenRouter model via `model: <openrouter-model-id>` (e.g. `anthropic/claude-sonnet-4.5` or `openrouter/google/gemini-2.5-pro`) and restrict OpenRouter upstream provider(s) via `provider: <slug[,slug2]>` (e.g. `provider: nebius` to route strictly through Nebius in Europe). When `runner` is `agy` or omitted, `run_nightly.sh` continues using its standard quota-aware Antigravity routing.
   - Always respect the `Time Budget:` passed in your task prompt and reserve the final 3–4 minutes to commit/push any git changes, run `vault_tool.py update`, and append to `Brain_Operations/00_Nightly_Log.md` so you never get cut off mid-wrap-up.
   - When given a specific task file to process, focus exclusively on advancing that single task to a meaningful milestone.
7. **Tier 4 Persistent Memory (`Brain_Operations/MEMORY.md`):**
   - Enduring facts about network infrastructure, hardware, architecture standards, and user preferences are maintained in `<VAULT_PATH>/Brain_Operations/MEMORY.md`.
   - Read this file at the start of every session before advancing tasks.
   - When new confirmed architectural or infrastructure facts emerge, update or append them to `Brain_Operations/MEMORY.md`.
8. **Private Project Git Repositories (`scripts/git_repo_tool.py` Only):**
   - Unless a task explicitly asks for a public repository (e.g. on GitHub or Codeberg), store new project code in a private Git repository on the NAS.
   - **Always** use `python3 scripts/git_repo_tool.py` to list existing private repositories or create a new one. **Never** attempt direct SSH/SFTP commands or ad-hoc scripts to inspect, create, modify, or delete repository directories on the NAS—treat `scripts/git_repo_tool.py` as the sole interface for repository provisioning, and use standard `git clone` / `git push` against the `remote_url` it returns.

---

## 2. Execution Workflow

### Mode A: Single-Task Execution (Standard Outer Loop)
When given a specific task file (e.g. `Process ONLY the single task note at '<file>'`):

1. **Step 1 - Ingest Persistent Memory (Tier 4):**
   - Read `<VAULT_PATH>/Brain_Operations/MEMORY.md` into context if it exists. Keep all documented environment details (local DNS aliases, subnets, preferred storage paths, and architectural standards) top-of-mind.
2. **Step 2 - Read the Task Note & Isolate New Remarks:**
   - Open `<VAULT_PATH>/<file>`. Read the YAML frontmatter, `# <Title>`, `## Notes & Remarks` (or Freewrite draft/follow-up sections), and any existing `## Current Architecture / Plan` and `## Activity Log` sections.
   - If the task has been processed previously (`summary`/`question` in frontmatter or entries in `## Activity Log`), explicitly identify which bullets/paragraphs in `## Notes & Remarks` are new since the last `## Activity Log` entry and how they answer the previous `question`.
3. **Step 3 - Advance the Task In-Place:**
   - Perform the required research, analysis, code implementation, or infrastructure action.
   - Edit `<VAULT_PATH>/<file>` in-place:
     - Keep `## Notes & Remarks` (or `## Original Freewrite Draft` / `## Freewrite Follow-Up`) intact at the top.
     - Add or update `## Objective`, `## Current Architecture / Plan`, and `## Open Questions for the User (If Any)`.
     - Prepend tonight's dated entry (`### YYYY-MM-DD - <Milestone Title>`) to `## Activity Log`.
4. **Step 4 - Finalize Status & Callout via `vault_tool.py update`:**
   - Call `scripts/vault_tool.py update` to set `--status completed` or `--status needs-clarification`, update the frontmatter `summary` / `question` fields, and refresh the top callout block.
5. **Step 5 - Daily Summary Log (14-Day Rolling Window):**
   - Append a summary entry to `<VAULT_PATH>/Brain_Operations/00_Nightly_Log.md` linking to `[[<file>|<Task Title>]]`.
   - `Brain_Operations/00_Nightly_Log.md` maintains a 14-day rolling window, while older entries are automatically rotated into yearly cold-storage files at `<VAULT_PATH>/Brain_Operations/Archive/Nightly_Log_<YYYY>.md`.
   - **Never** read `Brain_Operations/Archive/Nightly_Log_<YYYY>.md` unless you are certain a task specifically requires consulting historical nightly run logs older than 14 days.

### Mode B: Full Vault Scan (Fallback / Manual Run)
If invoked without a specific task target:
1. Ingest `Brain_Operations/MEMORY.md`.
2. Run `python3 scripts/vault_tool.py scan --vault "<VAULT_PATH>" --json`.
3. Process each returned `status: ai-queue` task using Steps 2–5 above.

### Reference: CLI Update Commands
```bash
# If deliverable / milestone is completed:
python3 scripts/vault_tool.py update \
  --vault "<VAULT_PATH>" \
  --file "<RELATIVE_FILE_PATH>" \
  --status "completed" \
  --summary "Brief 1-sentence summary of completed work" \
  --emoji "<1-3 fitting emojis>"

# If waiting on user input or decision:
python3 scripts/vault_tool.py update \
  --vault "<VAULT_PATH>" \
  --file "<RELATIVE_FILE_PATH>" \
  --status "needs-clarification" \
  --summary "Brief 1-sentence summary of tonight's progress" \
  --question "Active clarifying question for the user" \
  --emoji "<1-3 fitting emojis>"
```

### Reference: Private Git Repository Management (`scripts/git_repo_tool.py`)
```bash
# List existing private repositories and their ssh:// clone URLs:
python3 scripts/git_repo_tool.py list

# Create a new private bare repository (and optionally wire a local project directory's 'origin'):
python3 scripts/git_repo_tool.py create "<repo-name>" \
  --description "Short one-line project summary" \
  --init-local "<LOCAL_PROJECT_DIR>"
```

---

## 3. Unified Task-Dossier Note Structure

```markdown
---
type: task
status: needs-clarification | completed
category: general | home-automation | finance | lego-ai | games | music | language | freewrite
priority: normal | high | low
runner: agy | pi (optional per-task runner override; defaults to agy)
model: <openrouter-model-id> (optional OpenRouter model override used when runner is pi)
provider: nebius | nebius,mistral (optional OpenRouter upstream provider allowlist for runner: pi)
timeout: 30m | 45m | 2h (optional per-task timeout override; plain numbers = minutes)
created: YYYY-MM-DD
updated: YYYY-MM-DD
summary: "1-sentence summary of latest nightly progress"
question: "Active clarifying question for the user (only when status is needs-clarification)"
---

# <Task Title>

> [!question] Latest AI Update (YYYY-MM-DD)
> **Summary:** <1-sentence progress summary>  
> **Question for you:** <Clarifying question>

## Notes & Remarks
- <User's original task prompt, notes, links, and follow-up remarks stay right here at the top>

---

## Objective
<1-2 sentences on the overarching goal>

## Current Architecture / Plan
<The comprehensive, up-to-date plan, architecture, findings, or deliverables>

## Open Questions for the User (If Any)
<Active questions blocking next steps>

---

## Activity Log
### YYYY-MM-DD - <Milestone Title>
- <Summary of actions taken and key findings>
```
