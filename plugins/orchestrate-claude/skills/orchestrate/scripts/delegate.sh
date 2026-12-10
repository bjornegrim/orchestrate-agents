#!/bin/sh
# Usage: sh delegate.sh <role> [--resume <session-id>] < brief
#        sh delegate.sh --check [role]
# Runs an orchestrate role on the owner's Anthropic Console API key, never on the Claude login.
# The key is read from a file by an apiKeyHelper, so it is never in env or argv.
# A last stderr line starting "delegate: exit=" means claude ran; without it, nothing started.
# Exit: 0 ok (stdout is the result), 2 usage, 3 not configured or role refused,
#       4 credits exhausted, 5 key rejected, 6 other failure, 7 turn limit,
#       8 per-run cap (CLAUDE_DELEGATE_MAX_USD) reached.
set -u

dir="$HOME/.config/claude-delegate"
key=${CLAUDE_DELEGATE_KEY_FILE:-"$dir/key"}
home="$dir/orchestrate-home"
marker="$dir/exhausted"
plugin=$(cd "$(dirname "$0")/../../.." && pwd) || exit 6

usage() { echo "usage: delegate.sh <role> [--resume <session-id>] < brief | delegate.sh --check [role]" >&2; exit 2; }

check=; role=; resume=
while [ "$#" -gt 0 ]; do
  case "$1" in
    --check) check=1 ;;
    --resume) [ "$#" -ge 2 ] || usage; resume=$2; shift ;;
    -*) usage ;;
    *) [ -z "$role" ] || usage; role=$1 ;;
  esac
  shift
done
case "$resume" in *[!A-Za-z0-9-]*) usage ;; esac
[ -n "$role" ] || [ -n "$check" ] || usage

if [ -n "$role" ]; then
  case "$role" in '' | *[!a-z-]*) usage ;; esac
  agent="$plugin/agents/$role.md"
  [ -f "$agent" ] || { echo "delegate: unknown role $role" >&2; exit 2; }
  # The UI tester needs MCP browser tools, which the isolated config does not have.
  [ "$role" != sonnet-ui-tester ] || { echo "delegate: $role runs as a normal agent" >&2; exit 3; }
fi
[ -s "$key" ] || { echo "delegate: no key file" >&2; exit 3; }
command -v claude >/dev/null 2>&1 && command -v node >/dev/null 2>&1 ||
  { echo "delegate: claude or node not found" >&2; exit 3; }
if [ -n "$(find "$marker" -mmin -720 2>/dev/null)" ]; then
  # The first line is "<time> <reason>"; an older marker holds only the time.
  # shortcut: cut counts bytes; 1200 keeps a written reason (300 code points) whole, a longer hand-made line may split a character.
  reason=$(sed -n '1{s/^[^ ]* *//;s/sk-ant-[A-Za-z0-9_-]*/[redacted]/g;p;q;}' "$marker" 2>/dev/null | tr -d '\r' | cut -c1-1200)
  printf '%s\n' "delegate: credits marked exhausted less than 12 h ago ($marker)${reason:+: $reason}" >&2
  exit 4
fi

tmp=$(mktemp -d) || exit 6
trap 'rm -rf "$tmp"' EXIT

# Write a file only when its content changed, by rename, because parallel runs share it.
put() {
  cmp -s "$1" "$2" 2>/dev/null && return 0
  part=$(mktemp "$2.XXXXXX") && cat "$1" > "$part" && mv -f "$part" "$2" && return 0
  rm -f "$part"
  cmp -s "$1" "$2"
}

mkdir -p "$home" || exit 6
node -e '
  const fs = require("fs"), path = require("path");
  const [out, key, user, registry, lspOut] = process.argv.slice(1);
  const file = path.resolve(key).replace(/\\/g, "/");
  const read = f => { try { const j = JSON.parse(fs.readFileSync(f, "utf8")); return j && typeof j === "object" ? j : {}; } catch { return {}; } };
  // shortcut: the helper shell is unknown, so the path sits in double quotes; a path with " $ or ` breaks it.
  const settings = { apiKeyHelper: `node -e "process.stdout.write(require(\x27fs\x27).readFileSync(process.argv[1], \x27utf8\x27).trim())" "${file}"` };
  const owner = read(user);
  if (owner.permissions) settings.permissions = owner.permissions;
  fs.writeFileSync(out, JSON.stringify(settings, null, 2) + "\n");
  // The isolated config has no plugins, so pass the enabled language-server plugins of the owner,
  // or the LSP tool in the agent files resolves to nothing. A plugin with hooks or MCP servers
  // is skipped, because --plugin-dir loads all of it and those must stay out of these runs.
  // shortcut: user-scope plugins only; project-scope ones would need the settings of the project.
  const installed = read(registry).plugins || {};
  const dirs = [];
  for (const [id, on] of Object.entries(owner.enabledPlugins || {})) {
    if (on !== true || !Array.isArray(installed[id])) continue;
    for (const entry of installed[id]) {
      const dir = entry && entry.scope === "user" && typeof entry.installPath === "string" && entry.installPath;
      if (!dir) continue;
      const has = name => fs.existsSync(path.join(dir, name));
      const manifest = read(path.join(dir, ".claude-plugin", "plugin.json"));
      const lsp = has(".lsp.json") || manifest.lspServers;
      const extra = has("hooks") || has(".mcp.json") || manifest.hooks || manifest.mcpServers;
      if (lsp && !extra) dirs.push(dir.replace(/\\/g, "/"));
    }
  }
  fs.writeFileSync(lspOut, dirs.map(d => d + "\n").join(""));
' "$tmp/settings.json" "$key" "$HOME/.claude/settings.json" "$HOME/.claude/plugins/installed_plugins.json" "$tmp/lsp" || exit 6
put "$tmp/settings.json" "$home/settings.json" || exit 6

# Run claude without any inherited route to a Claude login or another provider.
# Every CLAUDE_* and ANTHROPIC_* variable goes, not only the auth ones: the desktop app
# sets about thirty, and CLAUDE_CODE_ENTRYPOINT=claude-desktop alone makes the API refuse
# a Console key with "credit balance is too low". Git Bash's path is kept for Windows.
isolated() (
  for name in $(env | sed -n -e 's/^\(CLAUDE_[A-Za-z0-9_]*\)=.*/\1/p' -e 's/^\(ANTHROPIC_[A-Za-z0-9_]*\)=.*/\1/p'); do
    case $name in CLAUDE_CODE_GIT_BASH_PATH) ;; *) unset "$name" ;; esac
  done
  CLAUDE_CONFIG_DIR="$home" exec claude "$@"
)

# The init event names the configured key even when a login wins, so ask auth status first.
isolated auth status --json < /dev/null 2>/dev/null | node -e '
  let text = "";
  process.stdin.on("data", d => text += d).on("end", () => {
    let auth = {};
    try { auth = JSON.parse(text); } catch {}
    if (auth.loggedIn && ["none", "api_key", "api_key_helper"].includes(auth.authMethod) && auth.apiKeySource === "apiKeyHelper") process.exit(0);
    process.stderr.write(`delegate: auth would use ${auth.authMethod}/${auth.apiKeySource}, not the delegate key\n`);
    process.exit(3);
  });
' || exit 3
[ -z "$check" ] || exit 0

meta() { sed -n "2,/^---/s/^$1:[[:space:]]*//p" "$agent" | tr -d ' \r'; }
# Shell commands are left to auto mode, which checks each one, instead of a blanket allow.
tools=$(meta tools | tr ',' '\n' | grep -vxE 'Bash|PowerShell' | paste -sd, -)
set -- -p --plugin-dir "$plugin" --agent "orchestrate:$role" --output-format stream-json --verbose \
  --permission-mode auto --allowedTools "$tools"
while IFS= read -r lsp; do set -- "$@" --plugin-dir "$lsp"; done < "$tmp/lsp"
effort=$(meta effort); turns=$(meta maxTurns)
[ -z "$effort" ] || set -- "$@" --effort "$effort"
[ -z "$turns" ] || set -- "$@" --max-turns "$turns"
[ -z "${CLAUDE_DELEGATE_MAX_USD:-}" ] || set -- "$@" --max-budget-usd "$CLAUDE_DELEGATE_MAX_USD"
[ -z "$resume" ] || set -- "$@" --resume "$resume"

isolated "$@" > "$tmp/out.jsonl"

node -e '
  const fs = require("fs");
  const [out, role, marker, ledger] = process.argv.slice(1);
  let init = {}, result = null;
  const models = new Set();
  for (const line of fs.readFileSync(out, "utf8").split("\n")) {
    let event;
    try { event = JSON.parse(line); } catch { continue; }
    if (event.type === "system" && event.subtype === "init") init = event;
    if (event.type === "assistant" && event.message && event.message.model) models.add(event.message.model);
    if (event.type === "result") result = event;
  }
  models.delete("<synthetic>");
  const text = result ? String(result.result ?? "") : "";
  const detail = result ? [text, ...(result.errors || [])].join("\n") : "";
  let code = 6;
  if (!result) code = 6;
  else if (/budget/.test(result.subtype || "")) code = 8;
  else if (/max_turns/.test(result.subtype || "")) code = 7;
  else if (!result.is_error) code = 0;
  else if (/credit balance|purchase credits|billing|insufficient (credits|funds)|usage limits/i.test(detail)) code = 4;
  else if ([401, 403].includes(result.api_error_status) || /\b40[13]\b|authentication_error|permission_error|invalid x-api-key/i.test(detail)) code = 5;
  // Only the error text is kept, never the raw stream, which can hold the brief and file contents.
  const redact = s => s.replace(/sk-ant-[A-Za-z0-9_-]*/g, "[redacted]");
  const status = result && result.api_error_status ? `status ${result.api_error_status}` : "";
  const said = redact(`${detail} ${status}`.replace(/\s+/g, " ").trim());
  // Code points, not UTF-16 units, so a cut never splits a surrogate pair.
  const reason = Array.from(said || (result ? String(result.subtype || "error") : "no result event")).slice(0, 300).join("");
  if (code === 4) fs.writeFileSync(marker, `${new Date().toISOString()} ${reason}\n`);
  if (code === 0) process.stdout.write(text + "\n");
  else if (detail) process.stderr.write(redact(detail) + "\n");
  const session = (result && result.session_id) || init.session_id || "";
  const cost = result && typeof result.total_cost_usd === "number" ? result.total_cost_usd : 0;
  const list = [...models];
  const row = { time: new Date().toISOString(), role, session_id: session, models: list, cost, exit: code };
  if (code !== 0) row.reason = reason;
  fs.appendFileSync(ledger, JSON.stringify(row) + "\n");
  process.stderr.write(`delegate: exit=${code} session=${session} models=${list.join(",")} cost=${cost}\n`);
  process.exit(code);
' "$tmp/out.jsonl" "$role" "$marker" "$dir/ledger.jsonl"
code=$?
case "$code" in 0 | 4 | 5 | 6 | 7 | 8) exit "$code" ;; *) exit 6 ;; esac
