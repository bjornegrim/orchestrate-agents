# Orchestrate: one mind in charge, the right model for each job

One entry point for coding work. A strong main session works out what you want, makes small fixes at once, and hands larger work to agents on fitting models with sharp briefs. The strongest model judges at the few points where a wrong decision is expensive.

There are two editions:

- **Claude Code (2.4.0)** is built for Claude Max: seven agents, three Fable gates, and an optional local model.
- **Codex (1.3)** is lean, for the smaller plans: three agents and no gates.

## Claude Code

### Requirements

- A plan that includes Fable, such as Max. Fable can take up to 50 % of the weekly limit and drains it faster than other models. On a plan where Fable bills to usage credits, the skill does not accept credits for you: if the oracle cannot run, a deep Opus reviewer takes the gate and the report says so. If you have already turned credits on, gate calls are billed to them.
- Claude Code 2.1.321 or later, for Fable 5.2.
- Git, and on Windows Git Bash, for the helper scripts. Node.js as well, if you use credits first.
- A main session on **Opus at high effort or above**. Choose it in the model picker, or run `/model opus` and then `/effort high`. Below that the skill warns and continues.

If `claude auth status` still shows your old plan after an upgrade, run `claude auth login`. Restarting is not enough.

### Install

```sh
claude plugin marketplace add bjornegrim/orchestrate-agents
claude plugin install orchestrate@orchestrate-agents
```

Start a new session. Run `/orchestrate:orchestrate`, or say "orchestrate: ...". It then stays in charge for the rest of the session: just write your next request, large or small.

### Credits first (optional)

If you have Anthropic Console API credits, the orchestrator runs its agents on them first and uses your plan only when they are missing, used up or rejected. The UI tester always runs on the plan, because it needs your browser tools.

Each run goes through `scripts/delegate.sh` in the skill. It starts `claude -p` with its own config directory, `~/.config/claude-delegate/orchestrate-home`, which holds no Claude login, and removes every inherited `CLAUDE_*` and `ANTHROPIC_*` variable except `CLAUDE_CODE_GIT_BASH_PATH`. The desktop app sets many of them, and its `CLAUDE_CODE_ENTRYPOINT` alone makes the API refuse the key as out of credit. Before each run it asks `claude auth status` in that setup and refuses to start unless the key helper is what will authenticate, so a run is billed to the key and never to your plan. The key is read from a file by an `apiKeyHelper` and is never put in the environment or on a command line. The `permissions` from `~/.claude/settings.json` are copied in, and Claude Code still reads your own `~/.claude/CLAUDE.md`. Your plugins, hooks and MCP servers are not loaded, with one exception: enabled user-scope language-server plugins without hooks or MCP servers, such as a TypeScript LSP plugin, are passed with `--plugin-dir`, so the agents' `LSP` tool works on credits too.

Delegated runs use auto permission mode: file edits are accepted, and each shell command is checked by Claude Code's auto-mode classifier instead of being asked about. Each role runs with the effort and turn limit from its agent file.

Setup:

1. Create a key in the Anthropic Console.
2. Save it, alone, in `~/.config/claude-delegate/key`, readable only by you (`chmod 600` where that applies). Or point `CLAUDE_DELEGATE_KEY_FILE` at another file.
3. Check it: `sh <plugin>/skills/orchestrate/scripts/delegate.sh --check` prints nothing and exits 0 when ready.

There is no spending cap: runs continue until the credits are used up. To set one per run, set `CLAUDE_DELEGATE_MAX_USD`. A run that reaches it stops and is not resumed: the job continues on the plan, and the orchestrator tells you. When the API says the credit balance is too low or a Console spend limit is reached, the helper writes `~/.config/claude-delegate/exhausted`, and the orchestrator uses the plan for the next 12 hours. Delete that file after you top up, or after upgrading from 2.1.0, which could set it by mistake when started from the desktop app. Every run adds a line with role, models and cost to `~/.config/claude-delegate/ledger.jsonl`. A failed run's line also has a `reason` field: the API's error text, or the run's stop reason, at most about 300 characters, with anything shaped like an Anthropic key replaced by `[redacted]`. The `exhausted` file keeps the same reason after its timestamp, and the orchestrator shows it when it falls back to the plan. Without a key file nothing changes.

### Three lanes

The orchestrator picks a lane for each request, and moves a job up if it grows.

| Lane | For | What happens |
| --- | --- | --- |
| Quick | Text, colours, spacing, a button, an obvious one-file fix | It just does it. No gates, and no agents unless your rules say to delegate even small changes: then a Sonnet worker makes the edit and the orchestrator checks it |
| Standard | Features and bugs at low risk | Workers build what spans several files. An Opus reviewer checks it |
| High | Money, saved data, migration, auth, security | Plan gate, build, deep review, release gate. Slower on purpose |

### Roles

| Role | Agent | Model | Effort | Does |
| --- | --- | --- | --- | --- |
| Orchestrator | your main session | Opus or better | high or above | Plan, decisions, briefs, integration, commit |
| Oracle | `fable-oracle` | Fable | high | Judges at the gates. Cannot edit |
| Specialist | `opus-specialist` | Opus | high | Unknown cause, migrations, large high-risk work |
| Reviewer | `opus-reviewer` | Opus | high | Tries to disprove a change |
| Deep reviewer | `opus-reviewer-deep` | Opus | xhigh | Reviews high risk, stands in for the oracle |
| Worker | `sonnet-worker` | Sonnet | medium | Bounded low-risk building |
| UI tester | `sonnet-ui-tester` | Sonnet | medium | Tries the app as a user |
| Scout | `haiku-scout` | Haiku | medium | Finds facts with file and line |

The reviewers and the UI tester are read-only by instruction, because they have a shell. The oracle is read-only by its tool list.

### Gates

High risk means money, saved data or schema, migration, auth, security, secrets, or publishing any of these.

| Gate | When | Verdict |
| --- | --- | --- |
| 1. Plan | High risk, unclear architecture, or a decision that is hard to reverse | Run, Change or Ask user |
| 2. Release | High risk, after an approved review and before commit | Release or Stop |
| 3. Deadlock | Two failed attempts at the same fault, or two failed reviews | Root cause and next experiment |

Small and ordinary jobs never reach Fable unless they deadlock or meet a gate 1 trigger.

A verdict is tied to a fingerprint of the reviewed files. A later edit voids it. After each gate the orchestrator reads the agent's log to see which model answered, because a safety fallback or a model restriction can change it.

A contained high-risk fix is built by the orchestrator, which already has the context. The deep review and both gates still run. If your own or the project's rules say to delegate even small changes, the Opus specialist builds that fix instead, and a Sonnet worker builds a low-risk change in one file.

### Local model (optional)

If your session has a local model behind an MCP server whose tools end in `local_status`, `local_investigate`, `local_ask`, `local_extract`, `local_classify`, `local_summarize` and `local_code`, the orchestrator decides by itself when to hand it work. Nothing changes without those tools.

- It calls `local_status` once per job and routes only categories whose measured `capabilities.<category>.enabled` is `true`. No measurement, or a model that is not loaded, means no local routing. It never starts or stops the local server.
- Read-only mapping can replace the Haiku scout, facts and summaries from large logs and documents can replace reading them, fixed-label sorting can go local, and a low-risk change in 1 to 4 files with an existing offline test can replace the Sonnet worker. Under a delegate rule that counts as the delegation.
- Never in the High lane, never for auth, sessions, cookies, secrets, money, schema, migration, publishing or protected paths, and never as a reviewer or at a gate. Agents never call it.
- A local result is a claim. Only server-verified quotes count. For code, the orchestrator ignores the model's own pass verdict, rejects changed tests or config the task did not ask for, reads the diff and runs the check itself. Any doubt sends that part back to the normal role once, without a local retry.
- The close report gets one line: `local: N calls, M accepted, K fell back`, with "code on request" added when local code ran because you asked.
- You can say in chat, in any language, "code locally" to allow local code even without a measurement (every trust step and the never list still apply), or turn local code or the whole local lane off and on again for the session. Only your words in chat count. On-demand servers that load the model on the first call get up to about 3 minutes of `local_status` retries.

`references/local.md` in the skill holds the full rules. `local_status` is expected to return a `capabilities` object: `{"thresholds": {...}, "categories": {"<category>": {"tool", "test_rate", "n", "hallucinations", "enabled"}}}`, or `null` when there is no valid measurement.

These rules are instructions to the orchestrator, not hooks. Nothing technically blocks a commit that skips them.

### The brief

```
Goal:     what is true when it is done
Why:      what the user is trying to achieve
Decided:  choices that are not to be reopened
Freedom:  what the agent decides itself, and when it stops
Files:    may change / may only read
Traps:    what can go wrong, and the rules that apply
Proof:    command, and the case that fails before and passes after
Risk:     low | high
```

`references/principles.md` in the skill holds six short principles, each a trigger and an instruction: test a premise that recent fixes share, list every other place that shows a changed value, add a new state in the pattern the existing states use, parse external input once at the boundary, plan for reruns and two writers, and prove sweeps and measurements. The orchestrator reads it with the brief guide and copies at most three that fit into a brief, under Files, Traps or Proof. The Quick lane never gets them.

### Changing the set

- **Model or effort:** edit `model` or `effort` in the agent file.
- **Browser for the UI tester:** its `tools` line names the MCP servers `obscura` and `playwright` (as a plugin). With other browser tools, replace `mcp__obscura__*` and `mcp__plugin_playwright_playwright__*` with `mcp__<your server>__*`.
- **Speed:** if you have set an advisor, agents can inherit it, and each call re-reads their whole transcript. `/advisor off` makes jobs faster at the cost of those second opinions.
- **An installed plugin is overwritten on update.** Keep your changes in a fork.

## Codex

```sh
codex plugin marketplace add bjornegrim/orchestrate-agents
```

Or in the Codex app: Plugins, Add plugin marketplace, source `https://github.com/bjornegrim/orchestrate-agents`.

A Codex plugin cannot carry custom agents. Clone the repository and copy the three files, also after an update:

```powershell
Copy-Item plugins\orchestrate-codex\agents\*.toml $HOME\.codex\agents\ -Force
```

```sh
mkdir -p ~/.codex/agents && cp plugins/orchestrate-codex/agents/*.toml ~/.codex/agents/
```

Restart Codex and say "orchestrate: ...".

| Role | Agent | Model | Effort |
| --- | --- | --- | --- |
| Scout | `luna_scout` | GPT-6 Luna | low |
| Worker | `sol_worker` | GPT-6.2 Sol | medium |
| Reviewer | `astra_reviewer` | GPT-6.3 Astra | high |

`skills/orchestrate/references/principles.md` holds the same six principles as the Claude edition, and the orchestrator copies at most three that fit into a brief. `astra_reviewer` also reads other screens, exports and user-facing text that describe the changed behaviour.

Run the main session on GPT-6.3 Astra too: the orchestrator plans and judges.

High-risk changes, and any multi-file or subagent-built change, are reviewed until no A or B finding remains, at most two rounds. After that Codex asks you.

If the sandbox blocks a commit, Codex reports the work as not committed and gives the command to run.

A custom agent inherits the parent's sandbox, approvals and MCP servers. The reviewer is read-only by instruction, so use a read-only or workspace-write sandbox if you need a hard guarantee.

## Upgrading from 1.x

**Breaking: the skill copy in the repository root is gone.**

- If you installed with `npx skills add`: that path now finds the Claude skill only, without its agents, and no longer serves Codex. Remove that copy and install the plugin as above.
- If you copied agents or the skill to `~/.claude/` by hand: remove those copies, or you will have two sets with different rules.
- If you have the Claude plugin:

  ```sh
  claude plugin marketplace update orchestrate-agents
  claude plugin update orchestrate@orchestrate-agents
  ```

- If you use Codex: copy the three `.toml` files again after the update, as shown above.
- If you run on the smallest Claude plan: 2.0 uses more quota than 1.x. To stay on version 1:

  ```sh
  claude plugin marketplace remove orchestrate-agents
  claude plugin marketplace add bjornegrim/orchestrate-agents#v1.0.0
  claude plugin install orchestrate@orchestrate-agents
  ```

## Tests

The tests make no model calls. They need Python 3.12 or later, PyYAML, Git and Node.js.

```sh
python -m unittest discover -s tests
```

## Sources

- Claude Code docs: subagents, model configuration, advisor, worktrees, skills.
- Claude Help Center: Max plan, Claude Fable models on your plan.
- OpenAI Codex docs: Subagents, Build skills, Models.
