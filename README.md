# Highground Manager

A local scrum board. Tasks start in the **Backlog**, move to the **Dashboard** (To Do → In Development → Reviewing → Done), and leave Done for the **Done Archive** 7 days after they got there. A task that is no longer needed is **canceled**: it shows in Done with a reddish pink background for 7 days, and then stays in **Canceled**.

Nothing to install: it runs on the Python standard library and a plain HTML/CSS/JS page.

## Quick start

You need Python 3 and Git. The skills also need an AI agent that reads skills, such as [Claude Code](https://claude.com/claude-code).

### 1. Install

**With an AI agent:** give it this prompt.

```text
Install Highground Manager from https://github.com/edwinb24/highground-manager for me.
Follow the section "Instructions for the AI agent" in its README. Ask me if I also want
the skills, and then ask me the setup questions.
```

**By hand:** run these commands in the folder that holds your projects. Leave out the last three lines if you only want the board.

```bash
git clone https://github.com/edwinb24/highground-manager.git
git clone https://github.com/edwinb24/claude-skills.git
mkdir -p ~/.claude/skills
cp -ri claude-skills/skills/* ~/.claude/skills/
```

On Windows, use Git Bash. `cp -ri` asks before it replaces a file: answer `n` and stop if you already have your own skills with these names.

### 2. Start the board

On Windows, double-click `Start Highground.bat`. On other systems, run `python server.py` in the `highground-manager` folder and open http://127.0.0.1:8765. A new board is empty.

### 3. Define your process

Open a new session of your agent in your project, and type:

```text
/setup-process
```

It looks at how your project already works, and asks how you want to plan, check, review and merge. "None" is a good answer to any of these. **Deployment is optional:** Highground works the same without steps to deploy to production, and you can add them later. The skill writes your answers to `highground-process.md`, which you can edit at any time. For example, a person who works alone could have:

```markdown
## Checks
- Run the tests. Nothing else.

## Saving the work
- Commit each finished task. Never push: I do that.

## Review
- I review medium and large tasks. The agent checks the smaller ones.

## Release
- None.
```

You can skip this step. Then you review everything, and the agent asks before it commits, pushes, merges or deploys.

To set up the board for your project too, say "Ask me the setup questions in the Highground README". They are in [Setup questions](#setup-questions), and they also work without the skills.

### 4. Work

Tell your agent what you want, in your own words:

| You say | What happens |
|---|---|
| "Plan a recipe app with me" | `project-development` interviews you and fills the board with tasks |
| "Work on R1" or "Do everything in To Do" | `task-development` does the tasks by your process and moves them across the board |
| "Add a search box" | It finds or creates the task, then does it |
| "Change my process: I want pull requests" | `setup-process` updates your process file |

## Instructions for the AI agent

Follow these steps whenever a user asks you to get, clone or install this repository, with or without the prompt above.

1. Ask the user where to put it, and suggest the folder that holds their projects. Then clone it there: `git clone https://github.com/edwinb24/highground-manager.git`
2. Check that Python 3 is available (developed with 3.12). There are no packages to install.
3. Start the board as in "Start it", and check that http://127.0.0.1:8765 answers. Port 8765 can already be in use, and `Start Highground.bat` stops the program that uses it. So check the port first, and use `python server.py --port <port>` when it's taken. The skills expect port 8765.
4. **Always ask the user this question, and wait for the answer:**

   > Do you also want the skills that work with this board? They plan projects and carry out tasks by a process that you define. They are in a separate repository: https://github.com/edwinb24/claude-skills

   - **Yes:** clone it next to this repository: `git clone https://github.com/edwinb24/claude-skills.git`. Then follow "Instructions for the AI agent" in its README. The setup questions in the next step take the place of its question about the process.
   - **No:** continue. The board works without the skills.
5. Ask the user the [setup questions](#setup-questions), and save the answers. If they want to do it later, continue: the board and the skills work with their defaults.
6. Tell the user what you installed and where, how to start the board, and what they can say next (the table in "Work"). Mention what they skipped, and that they can add it at any time. The collector is optional too: set it up only when the user asks.

### Setup questions

Ask these questions to finish the setup of the user's project.

- Look at the project first, and recommend an answer from what it already does.
- Ask two or three questions at a time. Leave out a question that an earlier answer settles, such as who merges when there are no branches.
- The user can skip any question. Then the value under "If skipped" applies.

You are done when the user has answered or skipped each question that applies, and the answers are saved.

**The project: for every user**

| | Ask | Save it in | If skipped |
|---|---|---|---|
| 1 | What is your project called, and which repos does it have? | The board: `POST /projects/add` and `POST /repos/add` | Added with the first task |
| 2 | Do you already have tasks for the board? | The board: `POST /tasks` | The board starts empty |
| 3 | Who reviews finished work: you, the agent, or does it depend on the size of the task? | `reviewerBySize` in the settings, and "Review" in the process file | The user reviews everything |

**The way of working: only with the skills**

| | Ask | Save it in the process file under | If skipped |
|---|---|---|---|
| 4 | What do you want to approve before the work starts? | "Planning" and "Development" | The plan, and the approach for large tasks |
| 5 | Does each task get its own branch, or does the agent work in the current checkout? | "Development" | The current checkout |
| 6 | Which checks must pass before a task is finished? | "Checks" | The checks that the repo already has |
| 7 | What may the agent do without asking: commit, push, open pull requests? | "Saving the work" | Nothing: it asks first |
| 8 | Who merges? | "Merge" | Only the user |
| 9 | When is a task done? | "Done" | When the user accepts the result |

**Deployment: optional, only with the skills**

10. Ask it in these words, so that the user knows they can say no:

    > This part is optional. Do you want to add steps to deploy your project to production? Highground works the same without them, and you can add them at any time.

    - **No, later or skipped:** write "None." under "Release" in the process file. The setup is complete without it, so ask nothing more about deployment.
    - **Yes:** ask which steps a deployment has, who does each one, and which branch deploys. Write them under "Release". If a branch other than the main branch deploys, also set `releaseBranch` in the settings.

**Metrics: optional, for every user**

11. Do you want the Metrics page to show data from GitHub? **Yes:** ask for the account and the repos, set `owner` and `repos` in the settings (and `mainBranch` when it isn't `main`), and follow "GitHub login". **No or skipped:** change nothing. The board doesn't need it.

**Save the answers**

- **The board:** use the [API](#api-for-scripts-and-claude).
- **The settings:** write `data/settings.json` as in [Settings](#settings), keep the keys that are already there, and restart the board.
- **The process file:** read the `SKILL.md` of the `setup-process` skill and follow it, with the answers above in place of its interview. Sections without a question here, such as "Sizes", keep the default of its template unless the user wants something else.

## Start it

Double-click **`Start Highground.bat`**. It starts the server in a minimized window and opens http://127.0.0.1:8765. If a server is already running on port 8765, it stops it first, so a changed `server.py` is always loaded.

Or from a terminal in this folder:

```bash
python server.py
```

To stop it, close the minimized "Highground Manager server" window (or press Ctrl+C in the terminal).

## How it works

| Area | What it does |
|---|---|
| Backlog | All planned tasks, grouped by project. **To Dashboard →** sends a task to To Do. |
| Dashboard | The page that opens first. Four columns: To Do, In Development, Reviewing and Done. Drag cards between columns or reorder them inside one. **← Backlog** on a To Do card sends it back. The bar on the left of a card has the color of its repo (`repoColors` in the settings; a repo that isn't listed gets a color from its name, and a task without a repo is grey). The repo's name is at the bottom right, next to the PR link, in a label with the same color. A card in Done shows the days until it moves to the Done Archive above the PR link. A card in Reviewing that a human reviews has light noise in its background, unless it has the stripes of a task that a human does. |
| Merged tasks | A task in Reviewing moves to Done by itself, within about a minute, when GitHub has its change in the main branch. See [Merged tasks](#merged-tasks). |
| Done Archive | Tasks that have been in Done for 7 days, grouped by project. **Reopen** sends one back to the backlog. |
| Canceled | Tasks that were canceled: during development it turned out that they are no longer needed, or you decided to leave them. Open the task and click **Cancel Task**, which asks first (API: status `canceled`). A done or archived task shows the button only after you click the pencil. Canceled tasks stay here, grouped by project and newest first, and never move to the Done Archive. **Reopen** sends one back to the backlog. |
| Tags | Each task has a **project**, a **repo** and any number of **work types** (Frontend, Backend, DevOps, …). Type a new project, repo or work type and it's remembered. |
| Size | Each task can be sized **Tiny**, **Small**, **Medium** or **Large**, or left unsized. Cards and backlog rows show the size as a coloured tag (blue, green, amber, red). |
| Reviewed by | Who reviews the change: 🧑 (human) or 🤖 (robot). A new size sets it from `reviewerBySize` in the settings; without settings, a human reviews every size. You or an agent can change it. Cards and backlog rows show the emoji. |
| Done by | Who does the task: an **agent** or a **human**. A new task is for an agent. A task for a human, such as a payment or a login that only you can do, has light diagonal stripes in the color of its repo, on the Dashboard, in the Backlog and in the Done Archive. |
| Task code | Each task has a code before its title: the first letter of its repo and a number, such as **B10** for a task of the repo `blog`. A task without a repo, or with several (`a, b`), shows a number only, such as **7**. Each letter counts up on its own (B10, then B11), and so do the number-only codes. |
| Blocked by | The tasks that must be done before a task can start. Dashboard cards show 🚫 and the codes of the blockers that are not Done or Canceled yet, such as **🚫 B3, B4**. Backlog rows show a red **Blocked** tag. The task dialog lists each blocker with its status, the tasks that this task **Blocks**, and when its blockers last changed. A blocked task can still move between columns: the tag is a warning. |
| Filters | Search plus project, repo, work-type and size filters, shared by all four task views (Backlog, Dashboard, Done Archive, Canceled). The size filter also has **Not sized**, to find tasks that still need a size. |

| Sidebar | Hidden by default. Open it with the menu button. **Task Dashboard** opens the four task pages (Backlog, Dashboard, Done Archive, Canceled); **Metrics** sits under it. |
| Metrics | Six tabs for one week, or for all weeks: **Summary**, **Errors**, **Auto-merge**, **Reviews**, **Time and cost** and **Retro** (see [Metrics](#metrics)). The page refreshes when it opens and every 5 minutes while it stays open. |

Click any task to open it. It opens read-only: the pencil at the top right makes the fields editable and shows **Save** and **Cancel Task**. An open task shows **Cancel Task** without the pencil too. The board never erases a task: only the API does (`DELETE`). A click on the background closes the task, and asks first when there are unsaved changes.

The pages show task titles with a capital on each word. The stored title doesn't change, and repo names and words such as `next/font` or `main.tsx` stay as they are.

## Metrics

The page opens on the current week, also when that week has no data yet. Weeks start on Monday, in the time zone of the computer that runs the server. "Not recorded" means that nobody logged that kind of data yet, and 0 means that it was logged and nothing happened.

A closed task is one that reached Done (on the day it got there) or was canceled (on its `canceledAt` day). A canceled task stays in the totals: closed tasks, errors, time and cost. Every statistic that splits the tasks into groups counts it as **Canceled** and never under its size: the pies and the table of task sizes, the time and cost by size, and the tasks by what your review asked for. The numbers about tasks that you reviewed by hand leave it out. The summary says how many of the closed tasks were canceled ("3 tasks were closed (1 canceled)").

| Tab | What it shows |
|---|---|
| Summary | A paragraph with the most important results compared with the week before (built by `overview` in `metrics.py`, without AI), four key numbers, the sizes of the closed tasks, this week and the week before, the pull requests marked for auto-merge, and the tasks that you reviewed by hand with how many needed a change |
| Errors | Errors per commit (the week, the week before, and the average of all weeks), tasks and errors per week, a list with the most frequent error first, errors by type, and errors and commits per repo |
| Auto-merge | How many pull requests that were marked for auto-merge merged without you, the ones that were stopped and why, and the percentages per repo |
| Reviews | The tasks for which you requested a change, each of those pull requests with the reason and the type of mistake, and the review loops until a pull request passed |
| Time and cost | The time that agents worked and the estimated cost, by task size and for each task |
| Retro | Ranked suggestions to improve your agent's setup, in four tabs: **Top 10**, **Conversations**, **What went wrong** and **Retro** (see [Weekly suggestions](#weekly-suggestions-claude-opus)). Mark each one as accepted, rejected or done |

- **An error** is a `blocker` or `must-fix` review finding, a failed test, a failed pull request check, a change that you requested, or a bug found after the merge. Suggestions and minor findings don't count.
- **The list of errors** counts errors with the same `pattern` as one error that occurred several times. Errors that occurred equally often are in order of importance: live in production, found by you after the merge, found by you in the review, blocker, failed test or check, must-fix.
- **Commits** are the commits on the main branch without merge commits.
- **A review loop:** a pull request that passes its first review has 1 loop, and each rejection adds 1.
- **Cost** is an estimate: the tokens at the prices of the Claude API (`PRICES` in `collect.py`), not your bill. Only the collector logs it.

## Skills

The skills in [claude-skills](https://github.com/edwinb24/claude-skills) use the API below. They know the board, and your process file says the rest, so the board doesn't impose a way of working. It also works without the skills.

## Task fields

| Field | What it holds |
|---|---|
| Title, Project, Repo, Work types | What the task is and where it belongs |
| Size | How big the task is: `tiny`, `small`, `medium`, `large`, or empty (not sized yet). The API also accepts `t`/`xs`, `s`/`sm`, `m`/`md`/`med` and `l`/`lg`, and rejects anything else with a 400. |
| Description | Who, what and why ("As a …, I want … so that …") |
| Reviewed by | `human`, `robot`, or empty for a task without a size. The API also accepts 🧑 and 🤖, and rejects anything else with a 400. A task gets the value of its size when it's created or sized. A new size changes the value only if it was the old size's default and the request doesn't send `reviewedBy`. |
| Done by (`doneBy`) | `agent` (the default) or `human`. The API also accepts `robot`, `person`, 🤖 and 🧑, and rejects anything else with a 400. A task saved before this field existed reads as `agent`. |
| Success criteria | The definition of done, testable by someone else. In small, medium and large tasks (`checklistSizes` in the settings) it's a checklist: one `- [ ] text` line per criterion, and whoever reviews changes it to `- [x] text`. The server turns plain lines into items when the text or the size changes. The task dialog shows the items as checkboxes. |
| Tests | Tests added or updated for the task, one per line |
| PR link | The task's pull request. Cards and backlog rows show a link with the PR's number, such as **PR 15 ↗**, when it's set (http/https only). A link that isn't a pull request, such as a commit, shows **PR ↗**. |
| Blocked by (`blockedBy`) | A list of task IDs that must be done first. The API also accepts a string such as `"id1, id2"`, and drops duplicates. It rejects an unknown ID, the task's own ID, and a loop (a blocker that already depends on this task) with a 400. Deleting a task removes it from every `blockedBy`. A task saved before this field existed reads as `[]`. |
| Code (`code`) | Set by the server, not by the API: the first capital letter of the repo plus the next number of that letter (`B10`), or the next plain number (`7`) when the task has no repo or several. Numbers only go up and a deleted task's code is never given again; the last number per letter is in `codeCounters` in `board.json`. Two repos with the same first letter share one series. A new repo with a different first letter gives the task the next code of that letter. Tasks saved before codes existed get theirs on the next load, oldest first. |
| Blocked (`blocked`) | Computed, not stored: `true` while one or more blockers is not `done`, `archived` or `canceled`. A canceled blocker is no longer needed, so it stops blocking. |
| Canceled at (`canceledAt`) | Set by the server when a task becomes `canceled`, and removed when it leaves that status. The Metrics page uses it as the day the task was closed. |

## Task links

Every task has its own link: `http://127.0.0.1:8765/#task/<task_id>`. Opening it shows the view the task is in and opens the task. The task dialog shows the link with a **Copy** button, and the API returns it as `link` (computed, not stored). Use it as the "Task" link in PRs.

## Status names

On this board, "In Progress" is **In Development** and "In Review" is **Reviewing**. The API accepts either name:

| Board column | API value | Also accepted |
|---|---|---|
| To Do | `todo` | `to_do`, `to-do` |
| In Development | `development` | `in_progress`, `in-progress`, `in_development` |
| Reviewing | `review` | `reviewing`, `in_review`, `in-review`, `checking_for_review` |
| Canceled | `canceled` | `cancelled`, `cancel` |

## Merged tasks

While the server runs, it checks the **PR link** of each task in Reviewing every minute, and moves the task to Done when the change is merged into the main branch (`mainBranch` in the settings):

- **A pull request link** (`https://github.com/<owner>/<repo>/pull/<number>`): the pull request is merged into the main branch.
- **A commit link** (`https://github.com/<owner>/<repo>/commit/<sha>`), for a change without a pull request: the main branch on GitHub contains that commit. A squash or rebase merge makes new commits, so link the pull request or the new commit instead.

A merge into another branch, such as a release, moves nothing. Only the merge counts: open success criteria don't hold a task back. A task without one of these links stays until you move it. To work on a merged task again, move it to In Development, not to Reviewing.

An open board shows the move when you return to its tab. The check needs `gh` (see [GitHub login](#github-login)). When it fails, the reason is in the server window, and the next check tries again.

## Data

Everything is saved in `data/board.json`. Before each save, the previous version is copied to `data/board.backup.json`. Back up `data/` if you want history; it's a plain JSON file.

The 7-day archive check runs whenever the board loads.

The Metrics page also uses these files in `data/`. All are plain text, one JSON object per line (except the cache):

| File | Written by | Content |
|---|---|---|
| `status-history.jsonl` | `server.py` | One line for every status change (create, move, merge, automatic archive): `{at, taskId, from, to}`. `from` is `null` for a new task. If this write fails, the board save still succeeds. |
| `dependency-history.jsonl` | `server.py` | One line for every change to a task's blockers: `{at, taskId, added, removed, blockedBy, reason}`. `blockedBy` is the full list after the change. `reason` is `create`, `edit` or `blocker deleted`. A save that sends the same list writes nothing. If this write fails, the board save still succeeds. |
| `events.jsonl` | `POST /api/events` | Review, gate, change, run, escape, retro and fix events (see "Event fields"). |
| `issues-archive.jsonl` | `metrics.py` | A copy of the new lines from the weekly review's `issues.jsonl` and `batch.jsonl`, without duplicates. The folder is `reviewsDir` in the settings, or the environment variable `HIGHGROUND_REVIEWS_DIR`. Without one, nothing is copied. |
| `friction.json` | `collect.py` | Interruptions, failed and denied tool calls and expensive steps per session, for 60 days (one JSON object). |
| `retro-state.json`, `retro.log`, `retro.lock` | `retro.py` | The finished steps of this week's run, the last 1,000 log lines, and a mark that a run works now. |
| `metrics-cache.json` | `metrics.py` | GitHub data, cached for 5 minutes. |

## Settings

The board needs no settings. To fit it to your own process and to fill the Metrics page, create `data/settings.json`, and restart the server after each change. Git ignores the file. Every key is optional:

```json
{
  "owner": "<github_account>",
  "repos": ["<repo_name>"],
  "repoColors": {"<repo_name>": "#2874c4"},
  "reviewerBySize": {"tiny": "robot", "small": "robot", "medium": "human", "large": "human"}
}
```

Make sure to replace `<github_account>` with the account or organization that owns your repos, and `<repo_name>` with the name of a repo.

| Key | What it holds | Without it |
|---|---|---|
| `owner`, `repos` | The GitHub repos that the Metrics page reads | No GitHub data |
| `repoColors` | A color for each repo. White text must be readable on it | A color from the name |
| `reviewerBySize` | `human` or `robot` for each size | `human` for every size |
| `checklistSizes` | The sizes whose success criteria are a checklist | `small`, `medium`, `large` |
| `mainBranch` | The branch that finished work goes into | `main` |
| `releaseBranch` | The branch that deploys, when it isn't the main branch. The collector never takes it for the branch of a task | Only the main branch is left out |
| `checksWorkflow` | The name of the GitHub Actions workflow that checks pull requests | No data about checks |
| `modelAccount` | The GitHub account of your agent. Its "Request changes" reviews don't count as yours | Every such review counts as yours |
| `recordedFrom` | The day from which each kind of data was logged, such as `{"review": "2026-12-02"}`. The kinds are `review`, `test`, `check`, `change`, `escape`, `gate` and `retro`. Weeks before it show "not recorded" | The day of the first record |
| `reviewsDir` | A folder with `issues.jsonl` review logs to copy into the metrics | Nothing is copied |

A wrong key or value gives a warning in the server window, and the default applies.

## GitHub login

The Metrics page, the collector and the check for merged tasks read pull requests, commits and failed workflow runs with the `gh` CLI. They use the `gh` login of the account that runs the server. Without a login, the Metrics page says "gh is not logged in" and shows the last cached GitHub data.

Run `gh auth login` once in a terminal, then click **Refresh** on the Metrics page. A token with read access to your repos is enough; for public repos, a fine-grained token with **Public repositories (read-only)** and no permissions will do. A refresh is skipped while the cache is less than 60 seconds old.

## Collector (hourly, Claude Haiku)

Optional, and off until you set it up: schedule `python collect.py` every hour, for example with Task Scheduler or cron. It reads your Claude Code logs, works without the server, and needs `owner` and `repos` in the settings.

- **Code** finds new agent logs in `~/.claude/projects`, counts tokens and active minutes, and checks each value against the log. It logs a `run` event for each task that a session worked on, when the session has been idle for 2 hours.
  - A session worked on a task when it opened the task's pull request or moved the task to In Development. The work belongs to the task that the last command named, by its ID, pull request or branch. Tasks that one command names together share the time and the cost equally.
  - Minutes leave out the time before your messages and pauses of more than 5 minutes, so a task that waits for your review costs no time. Work after a task is done doesn't count.
  - Tokens leave out cache reads, and the cost includes them. A model without a price in `PRICES` gives no event and a line in the log.
- **Haiku** (`claude-haiku-4-5`, no tools) gets `haiku-instructions.md` plus the task and final message of an agent that gave a verdict, with secrets removed by pattern. It returns the fields of the review. No new review means no Haiku call. A run makes 10 calls at most, and a failed log is tried 3 times.
- Events that the workflow logs itself win: the collector skips a PR that already has one. Its findings go straight into `issues-archive.jsonl` (`"collector": true`), so they never start the weekly review.
- **Friction** (`friction.py`, code only) notes where an agent lost time in each session: when you interrupted it and what you wrote next, tool calls that failed or were denied, tool results of 25,000 characters or more, and files that it read 4 times or more. Secrets are removed by pattern. The weekly suggestions use it.
- `data/collector-state.json` holds what is done, and `data/collector.log` the last 1,000 lines.

Show what a run would log, without writing events (it can call Haiku):

```bash
python collect.py --dry-run
```

## Weekly suggestions (Claude Opus)

Optional, and off until you set it up: schedule `python retro.py` every day. It works on the first day of the week that the computer is on, and does nothing on the other days. It needs the skills `conversation-retro`, `went-wrong-retro` and `retro` in `~/.claude/skills`, and reads them at each run, so a change to a skill also changes the list.

A run has seven agents. They can only read files, and `retro.py` saves the result:

| Step | Agents | What they do |
|---|---|---|
| Write | One for each list | **Conversations** and **What went wrong** read what the skill's `extract.py` finds. **Retro** reads the 5 sessions with the most friction. Each returns 10 suggestions at most |
| Rank | A new one for each list | Leaves out the weak suggestions and ranks the others. It has no tools and reads only the list |
| Top 10 | One | Picks the 10 most useful of the three lists |

- **Period:** from the end of the last finished run, or 7 days the first time, and 28 days at most. "What went wrong" also reads the older reports, to see what repeats.
- **Your decisions:** each writer gets the suggestions of the last 90 days with your decision, so a rejected one doesn't come back.
- **A failure** saves no suggestions. The next day repeats only the steps that failed, 3 tries a week at most. `data/retro.log` says why, and also why a suggestion was left out.
- **Cost:** the page shows the estimate at API prices, with the failed steps but without a step that ran out of time. A writer stops at 5 US dollars and a ranking agent at 1.

Run it now, also when this week's run is done:

```bash
python retro.py --force
```

## API (for scripts and Claude)

Base URL: `http://127.0.0.1:8765/api`

The server refuses requests that another website could send. This covers every route:

- `Host` must be `127.0.0.1` or `localhost` with the server's port. Otherwise the answer is 403.
- A write with an `Origin` header from another origin gets 403.
- `POST` and `PATCH` need `Content-Type: application/json`. Otherwise the answer is 415.

| Method | Path | Body | Purpose |
|---|---|---|---|
| GET | `/board` | | Projects, repos, work types and all tasks (each with its `link` and `blocked`) |
| GET | `/tasks/<id>` | | One task, with its `link` and `blocked` |
| GET | `/tasks/<id>/history` | | `{taskId, status[], dependencies[]}`: the task's lines from `status-history.jsonl` and `dependency-history.jsonl`, oldest first |
| POST | `/tasks` | `{title, project, repo, workTypes[], size, reviewedBy, doneBy, description, successCriteria, tests, prLink, status, blockedBy[]}` | Create a task (`status` defaults to `backlog`, `size` to empty, `reviewedBy` to the value of the size, `doneBy` to `agent`) |
| PATCH | `/tasks/<id>` | any task fields | Update a task or move it (`status`: `backlog`, `todo`, `development`, `review`, `done`, `archived`, `canceled`, or an alias from "Status names") |
| DELETE | `/tasks/<id>` | | Delete a task |
| POST | `/projects/add`, `/repos/add`, `/workTypes/add` | `{name}` | Add a tag value |
| DELETE | `/projects/<name>` (same for repos, workTypes) | | Remove a tag value |
| GET | `/metrics` (`?force=1`) | | The weekly numbers of the Metrics page. `force=1` skips the cache only if the cache is more than 60 seconds old. Returns status 500 with `{error}` if `metrics.py` is missing or fails. The board keeps working. |
| POST | `/events` | an event (see "Event fields") | Log an event. An invalid event gets 400. |

### Event fields

Every event has `kind`. The server adds `at` (UTC time) if you leave it out. Unknown keys are rejected.

| kind | Required | Optional |
|---|---|---|
| `review` | `repo`, `pr`, `verdict` (`approved` or `changes_requested`), `round` (whole number, 1 or more) | `sha`, `taskId`, `size`, `reviewer`, `findings` (whole number) |
| `gate` | `repo`, `pr`, `decision` (`pass`, `stop` or `not_ready`) | `sha`, `taskId`, `size`, `marked` (`auto` when the pull request was marked for auto-merge, or `human`), `reason` |
| `change` | `repo`, `pr`, `reason`, `category` (`bug`, `missed_requirement`, `design`, `repo_rule`, `security`, `performance`, `missing_test`, `documentation` or `out_of_scope`) | `taskId`, `size`, `file`, `pattern`, `why` |
| `run` | `repo`, `tokens` (whole number), and `taskId` or `pr` | `size`, `model`, `pattern` (`single`, `builder_verifier`, `parallel`, `best_of_n`, `council`, `specialist_reviewers`, `combined`), `agents` (whole number), `minutes` (number), `cost` (US dollars) |
| `escape` | `repo`, `causedByPr` | `taskId`, `stage` (`user` or `after_deploy`), `issue`, `category` (as in `change`), `file`, `pattern`, `why` |
| `retro` | `suggestion` | `why`, `evidence`, `fix`, `level` (as in `fix`), `repo`, `list` (`conversation`, `went_wrong` or `retro`; without one it shows under Retro), `rank` and `top` (the place in its list and in the top 10, 1 or more), `id` (the server makes one) |
| `retro_status` | `id` (of a suggestion), `status` (`open`, `accepted`, `rejected` or `done`) | The last one counts |
| `retro_run` | `since` (the start of the period) | `cost` (US dollars). `retro.py` logs one for each finished run |
| `fix` | `pattern`, `level` (`architecture`, `types_lint`, `test` or `rule`) | Stored, but not on the Metrics page |

Example: log a review.

```bash
curl -X POST http://127.0.0.1:8765/api/events -H "Content-Type: application/json" -d "{\"kind\": \"review\", \"repo\": \"<repo_name>\", \"pr\": <pr_number>, \"verdict\": \"approved\", \"round\": 1}"
```

Make sure to replace `<repo_name>` with the repo name and `<pr_number>` with the pull request number.

Example: add a task to the backlog.

```bash
curl -X POST http://127.0.0.1:8765/api/tasks -H "Content-Type: application/json" -d "{\"title\": \"<task_title>\", \"project\": \"<project_name>\", \"repo\": \"<repo_name>\", \"workTypes\": [\"Frontend\"], \"size\": \"medium\"}"
```

Make sure to replace `<task_title>`, `<project_name>` and `<repo_name>` with your values.

Example: size an existing task.

```bash
curl -X PATCH http://127.0.0.1:8765/api/tasks/<task_id> -H "Content-Type: application/json" -d "{\"size\": \"large\"}"
```

Make sure to replace `<task_id>` with the task's ID (the last part of its task link).

Example: set the tasks that block a task. Send the full list: it replaces the old one, and `[]` removes every blocker.

```bash
curl -X PATCH http://127.0.0.1:8765/api/tasks/<task_id> -H "Content-Type: application/json" -d "{\"blockedBy\": [\"<blocker_task_id>\"]}"
```

Make sure to replace `<task_id>` with the ID of the task that waits, and `<blocker_task_id>` with the ID of the task that must be done first.

## Files

```
server.py                 Local server and JSON API
metrics.py                Calculates the metrics per week, logs events, copies review issues
merges.py                 Asks GitHub whether a task's change is merged
collect.py                Hourly collector
haiku-instructions.md     Haiku's instructions
friction.py               Finds where an agent lost time in a session (for collect.py and retro.py)
retro.py                  Weekly suggestions for the Retro tab
test_friction.py          Tests for friction.py (python -m unittest test_friction)
test_retro.py             Tests for retro.py (python -m unittest test_retro)
test_collect.py           Tests for collect.py (python -m unittest test_collect)
test_server.py            Tests for server.py (python -m unittest test_server)
test_metrics.py           Tests for metrics.py (python -m unittest test_metrics)
test_merges.py            Tests for the check for merged tasks (python -m unittest test_merges)
settings.py               Reads data/settings.json
testing_settings.py       Settings that the tests use instead of yours
test_settings.py          Tests for settings.py and for a new user (python -m unittest test_settings)
static/index.html         Page layout and sidebar
static/styles.css         Styles
static/app.js             Board logic (views, filters, drag and drop, task form)
static/metrics.js         Metrics page logic
static/charts.js          Draws the line, column and pie charts
static/metrics.css        Metrics page styles
data/settings.json        Your settings (optional, you create it)
data/board.json           Your tasks (created on first save)
data/status-history.jsonl Status changes
data/dependency-history.jsonl Changes to each task's blockers
data/events.jsonl         Logged events
data/issues-archive.jsonl Archived review issues
data/metrics-cache.json   Cached GitHub data
Start Highground.bat      Double-click launcher
```
