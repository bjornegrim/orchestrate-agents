"""Offline checks. Run: python -m unittest discover -s tests"""

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CLAUDE = ROOT / "plugins" / "orchestrate-claude"
SKILL = CLAUDE / "skills" / "orchestrate"
SCRIPTS = SKILL / "scripts"


def git_shell():
    """Return sh and an environment where its core tools resolve."""
    env = os.environ.copy()
    if os.name != "nt":
        return shutil.which("sh"), env
    exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
    for parent in Path(exec_path).parents:
        sh = parent / "usr" / "bin" / "sh.exe"
        if sh.exists():
            # Started outside Git Bash, sh finds neither mktemp nor sort without this.
            env["PATH"] = f"{sh.parent}{os.pathsep}{env['PATH']}"
            return str(sh), env
    raise RuntimeError("Git for Windows sh.exe not found")


SH, ENV = git_shell()


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orchestrate test "))
        self.addCleanup(shutil.rmtree, self.tmp, onexc=self._force_remove)

    @staticmethod
    def _force_remove(func, path, _exc):
        os.chmod(path, 0o700)  # git objects are read-only on Windows
        func(path)

    def run_script(self, name, *args, cwd=None):
        return subprocess.run(
            [SH, str(SCRIPTS / name), *map(str, args)],
            cwd=cwd or self.tmp, env=ENV, capture_output=True, text=True,
        )


class SnapshotTests(TempCase):
    def setUp(self):
        super().setUp()
        self.git("init", "-q")
        # The Windows default, where line-ending conversion could split the two ids.
        self.git("config", "core.autocrlf", "true")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
            cwd=self.tmp, env=ENV, capture_output=True, text=True, check=True,
        ).stdout.strip()

    def write(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, **files):
        for name, text in files.items():
            self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "-qm", "base")

    def snap(self, *paths, cwd=None):
        result = self.run_script("snapshot.sh", *paths, cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout.strip(), r"^[0-9a-f]{40,64}$")
        return result.stdout.strip()

    def test_changes(self):
        self.commit(changed="a\n", gone="b\n")
        self.write("changed", "a2\n")
        (self.tmp / "gone").unlink()
        self.write("new", "n\n")
        self.write("secret.env", "not named\n")
        tree = self.snap("changed", "gone", "new")
        status = self.git("diff", "--name-status", "HEAD", tree).splitlines()
        self.assertEqual(sorted(status), ["A\tnew", "D\tgone", "M\tchanged"])

    def test_untracked_edit(self):
        self.commit(base="a\n")
        self.write("new", "one\n")
        before = self.snap("new")
        self.write("new", "two\n")
        self.assertNotEqual(before, self.snap("new"))

    def test_no_commits(self):
        self.write("first", "a\n")
        tree = self.snap("first")
        self.assertEqual(self.git("ls-tree", "--name-only", tree), "first")

    def test_no_args(self):
        result = self.run_script("snapshot.sh")
        self.assertEqual((result.returncode, result.stdout), (2, ""))

    def test_missing_path_fails(self):
        self.commit(base="a\n")
        result = self.run_script("snapshot.sh", "no-such-file")
        self.assertTrue((SCRIPTS / "snapshot.sh").exists())
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_index_untouched(self):
        self.commit(base="a\n")
        self.write("staged", "s\n")
        self.git("add", "staged")
        self.write("base", "a2\n")
        before = self.git("write-tree")
        self.snap("base")
        self.assertEqual(before, self.git("write-tree"))

    def test_spaces_and_subdir(self):
        self.commit(base="a\n")
        self.write("dir with space/a b.txt", "x\n")
        from_root = self.snap("dir with space/a b.txt")
        self.assertEqual(from_root, self.snap("a b.txt", cwd=self.tmp / "dir with space"))
        self.assertIn("dir with space/a b.txt", self.git("ls-tree", "-r", "--name-only", from_root))

    def test_unrelated_staged(self):
        self.commit(base="a\n")
        self.write("base", "a2\n")
        self.write("other", "x\n")
        approved = self.snap("base")
        self.git("add", "base")
        self.assertEqual(self.git("write-tree"), approved)
        self.git("add", "other")
        self.assertNotEqual(self.git("write-tree"), approved)


class ServedModelTests(TempCase):
    def log(self, *rows, agent="abc123"):
        path = self.tmp / "project" / "session" / "subagents" / f"agent-{agent}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = (json.dumps(row, separators=(",", ":")) for row in rows)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    @staticmethod
    def requested(model):
        return {"type": "api-request", "params": {"model": model}}

    @staticmethod
    def answered(model, text="ok"):
        message = {"model": model, "role": "assistant", "content": [{"type": "text", "text": text}]}
        return {"type": "assistant", "message": message}

    def served(self, agent="abc123"):
        return self.run_script("served-model.sh", agent, self.tmp)

    def test_served_ignores_requested(self):
        quoted = '"message":{"model":"claude-fable-5-2"'
        self.log(self.requested("claude-fable-5-2"), self.answered("claude-opus-4-8", quoted))
        result = self.served()
        self.assertEqual((result.returncode, result.stdout.split()), (0, ["claude-opus-4-8"]))

    def test_served_mixed(self):
        self.log(
            self.answered("claude-opus-4-8"),
            self.answered("claude-fable-5-2"),
            self.answered("claude-opus-4-8"),
        )
        self.assertEqual(self.served().stdout.splitlines(), ["claude-fable-5-2", "claude-opus-4-8"])

    def test_served_missing(self):
        self.assertEqual(self.served().returncode, 3)

    def test_served_no_answer(self):
        self.log(self.requested("claude-fable-5-2"))
        self.assertEqual(self.served().returncode, 3)

    def test_served_rejects_wildcard_id(self):
        self.log(self.answered("claude-fable-5-2"))
        # MSYS expands a glob that matches in cwd, so use one that matches only the log name.
        result = self.served("abc*")
        self.assertEqual((result.returncode, result.stdout), (2, ""))


SCRUBBED = (
    "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_REMOTE", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "CLAUDE_SECURESTORAGE_CONFIG_DIR",
    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "CLAUDE_CODE_HOST_AUTH_ENV_VAR",
    # Set by the desktop app; the entrypoint made the API refuse the key as out of credit.
    "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_ACCOUNT_UUID", "CLAUDE_CODE_ORGANIZATION_UUID",
    "CLAUDE_CODE_SIMPLE", "ANTHROPIC_MODEL",
)
# What `claude auth status --json` printed with the helper in the isolated directory.
HELPER_AUTH = {"loggedIn": True, "authMethod": "none", "apiProvider": "firstParty", "apiKeySource": "apiKeyHelper"}
# The desktop app reports "none"; a plain terminal reports "api_key_helper".
HELPER_METHODS = ("none", "api_key", "api_key_helper")
KEY = "sk-ant-api03-stub-key-never-shown"


class DelegateTests(TempCase):
    """delegate.sh against a fake claude on PATH. No model calls."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.state = self.home / ".config" / "claude-delegate"
        self.state.mkdir(parents=True)
        (self.state / "key").write_text(KEY + "\n", encoding="utf-8")
        user = self.home / ".claude"
        user.mkdir()
        (user / "settings.json").write_text(
            json.dumps({"env": {"X": "1"}, "permissions": {"deny": ["Bash(rm:*)"]}}), encoding="utf-8")
        (user / "CLAUDE.md").write_text("owner rules\n", encoding="utf-8")
        self.stub = self.tmp / "stub"
        self.stub.mkdir()
        record = self.stub.as_posix()
        (self.stub / "claude").write_text(
            "#!/bin/sh\n"
            f"cd '{record}'\n"
            'if [ "$1" = auth ]; then env > auth-env; cat auth.json; exit; fi\n'
            ": > called\n"
            "printf '%s\\n' \"$@\" > argv\n"
            "env > env\n"
            "cat > stdin\n"
            "cat events.jsonl 2>/dev/null\n",
            encoding="utf-8", newline="\n",
        )
        os.chmod(self.stub / "claude", 0o755)
        self.auth(HELPER_AUTH)
        self.env = {**ENV, "HOME": str(self.home), "PATH": f"{self.stub}{os.pathsep}{ENV['PATH']}"}
        for name in (*SCRUBBED, "CLAUDE_DELEGATE_MAX_USD", "CLAUDE_DELEGATE_KEY_FILE"):
            self.env.pop(name, None)

    def auth(self, status):
        (self.stub / "auth.json").write_text(json.dumps(status), encoding="utf-8")

    def events(self, *models, source="apiKeyHelper", **result):
        rows = [{"type": "system", "subtype": "init", "session_id": "s-1", "apiKeySource": source}]
        rows += [{"type": "assistant", "message": {"model": m, "content": []}} for m in models]
        rows.append({"type": "result", "subtype": "success", "is_error": False, "result": "done",
                     "session_id": "s-1", "total_cost_usd": 0.25, **result})
        text = "\n".join(json.dumps(row) for row in rows) + "\n"
        (self.stub / "events.jsonl").write_text(text, encoding="utf-8", newline="\n")

    def delegate(self, *args, brief="the brief\n", **env):
        (self.stub / "called").unlink(missing_ok=True)
        return subprocess.run(
            [SH, str(SCRIPTS / "delegate.sh"), *args], cwd=self.tmp, env={**self.env, **env},
            input=brief, capture_output=True, text=True, encoding="utf-8",
        )

    def called(self):
        return (self.stub / "called").exists()

    def argv(self):
        return (self.stub / "argv").read_text(encoding="utf-8").splitlines()

    def option(self, name):
        argv = self.argv()
        return argv[argv.index(name) + 1] if name in argv else None

    def stub_env(self):
        rows = (self.stub / "env").read_text(encoding="utf-8").splitlines()
        return dict(row.split("=", 1) for row in rows if "=" in row)

    def last_line(self, result):
        return result.stderr.strip().splitlines()[-1]

    def test_ok_prints_result_and_ledger(self):
        self.events("claude-opus-5-5", "<synthetic>", "claude-opus-5-5", "claude-haiku-4-5")
        result = self.delegate("opus-specialist")
        self.assertEqual((result.returncode, result.stdout), (0, "done\n"), result.stderr)
        self.assertEqual(
            self.last_line(result),
            "delegate: exit=0 session=s-1 models=claude-opus-5-5,claude-haiku-4-5 cost=0.25",
        )
        rows = (self.state / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 1)
        row = json.loads(rows[0])
        self.assertEqual(set(row), {"time", "role", "session_id", "models", "cost", "exit"})
        self.assertEqual(
            (row["role"], row["session_id"], row["models"], row["cost"], row["exit"]),
            ("opus-specialist", "s-1", ["claude-opus-5-5", "claude-haiku-4-5"], 0.25, 0),
        )
        self.assertEqual((self.stub / "stdin").read_text(encoding="utf-8"), "the brief\n")

    def test_arguments(self):
        self.events("claude-opus-5-5")
        self.delegate("opus-specialist")
        self.assertEqual(self.option("--agent"), "orchestrate:opus-specialist")
        # Shell commands go through auto mode's checks, never a blanket allow.
        self.assertEqual(self.option("--allowedTools"), "Read,Grep,Glob,LSP,Edit,Write")
        self.assertEqual(self.option("--permission-mode"), "auto")
        self.assertEqual((self.option("--effort"), self.option("--max-turns")), ("high", "120"))
        self.assertEqual(self.option("--output-format"), "stream-json")
        self.assertIn("--verbose", self.argv())
        self.assertIn("-p", self.argv())
        plugin = self.option("--plugin-dir")
        self.assertTrue(plugin.endswith("/plugins/orchestrate-claude"), plugin)
        self.assertNotIn("--bare", self.argv())
        self.assertIsNone(self.option("--max-budget-usd"), "no spending cap unless the owner sets one")
        self.assertIsNone(self.option("--resume"))
        config = self.stub_env()["CLAUDE_CONFIG_DIR"]
        self.assertTrue(config.endswith("/.config/claude-delegate/orchestrate-home"), config)

    def test_effort_and_turns_from_the_agent_file(self):
        self.events("claude-opus-5-5")
        for role, (_, effort, turns, _) in AGENTS.items():
            if role == "sonnet-ui-tester":
                continue
            with self.subTest(role=role):
                self.assertEqual(self.delegate(role).returncode, 0)
                self.assertEqual(self.option("--agent"), f"orchestrate:{role}")
                self.assertEqual((self.option("--effort"), self.option("--max-turns")), (effort, str(turns)))

    def test_enabled_language_servers_load(self):
        user = self.home / ".claude"
        cache = self.tmp / "cache"
        plugins = {}
        names = ("dot-lsp", "manifest-lsp", "off-lsp", "no-lsp", "project-lsp", "hooks-lsp", "mcp-lsp")
        for name in names:
            folder = cache / name
            (folder / ".claude-plugin").mkdir(parents=True)
            manifest = {"name": name}
            if name == "manifest-lsp":
                manifest["lspServers"] = {"ts": {"command": "x"}}
            if name == "mcp-lsp":
                manifest["mcpServers"] = {"s": {"command": "x"}}
            (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
            if name not in ("manifest-lsp", "no-lsp"):
                (folder / ".lsp.json").write_text("{}", encoding="utf-8")
            if name == "hooks-lsp":
                (folder / "hooks").mkdir()
            scope = "project" if name == "project-lsp" else "user"
            plugins[f"{name}@m"] = [{"scope": scope, "installPath": str(folder)}]
        # Malformed entries are skipped, not fatal.
        plugins["null-entry@m"] = [None]
        plugins["object-entry@m"] = {"scope": "user"}
        (user / "plugins").mkdir()
        (user / "plugins" / "installed_plugins.json").write_text(
            json.dumps({"version": 2, "plugins": plugins}), encoding="utf-8")
        enabled = {f"{name}@m": name != "off-lsp" for name in names}
        enabled.update({"null-entry@m": True, "object-entry@m": True})
        (user / "settings.json").write_text(json.dumps({"enabledPlugins": enabled}), encoding="utf-8")
        self.events("claude-haiku-5-5")
        self.assertEqual(self.delegate("haiku-scout").returncode, 0)
        argv = self.argv()
        dirs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--plugin-dir"]
        self.assertTrue(dirs[0].endswith("/plugins/orchestrate-claude"), dirs)
        self.assertEqual(dirs[1:], [(cache / "dot-lsp").as_posix(), (cache / "manifest-lsp").as_posix()])
        settings = json.loads((self.state / "orchestrate-home" / "settings.json").read_text(encoding="utf-8"))
        self.assertNotIn("enabledPlugins", settings)

    def test_no_registry_adds_no_plugins(self):
        self.events("claude-haiku-5-5")
        self.assertEqual(self.delegate("haiku-scout").returncode, 0)
        self.assertEqual(self.argv().count("--plugin-dir"), 1)
        (self.home / ".claude" / "settings.json").write_text("null", encoding="utf-8")
        self.assertEqual(self.delegate("haiku-scout").returncode, 0)
        self.assertEqual(self.argv().count("--plugin-dir"), 1)

    def test_budget_and_resume_when_asked(self):
        self.events("claude-opus-5-5")
        self.delegate("opus-reviewer", "--resume", "0a1b-2c3d", CLAUDE_DELEGATE_MAX_USD="2.5")
        self.assertEqual(self.option("--max-budget-usd"), "2.5")
        self.assertEqual(self.option("--resume"), "0a1b-2c3d")
        result = self.delegate("opus-reviewer", "--resume", "x;rm")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.called())

    def test_auth_env_scrubbed_and_key_hidden(self):
        self.events("claude-opus-5-5")
        result = self.delegate("haiku-scout", CLAUDE_CODE_GIT_BASH_PATH="C:/Git/bin/bash.exe",
                               **{name: "inherited" for name in SCRUBBED})
        self.assertEqual(result.returncode, 0, result.stderr)
        env = self.stub_env()
        self.assertIn("CLAUDE_CODE_GIT_BASH_PATH", env)
        auth_env = (self.stub / "auth-env").read_text(encoding="utf-8")
        for name in SCRUBBED:
            self.assertNotIn(name, env)
            self.assertNotIn(f"{name}=", auth_env)
        for path in ("argv", "env", "stdin", "auth-env"):
            self.assertNotIn(KEY, (self.stub / path).read_text(encoding="utf-8"), path)
        self.assertNotIn(KEY, result.stdout + result.stderr)
        self.assertNotIn(KEY, (self.state / "ledger.jsonl").read_text(encoding="utf-8"))

    def test_isolated_config(self):
        self.events("claude-opus-5-5")
        self.delegate("haiku-scout")
        home = self.state / "orchestrate-home"
        settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(set(settings), {"apiKeyHelper", "permissions"})
        self.assertEqual(settings["permissions"], {"deny": ["Bash(rm:*)"]})
        self.assertNotIn(KEY, settings["apiKeyHelper"])
        # Claude Code reads the real ~/.claude/CLAUDE.md, so a copy would only mislead.
        self.assertFalse((home / "CLAUDE.md").exists())
        self.assertFalse((home / ".credentials.json").exists())
        helper = subprocess.run([SH, "-c", settings["apiKeyHelper"]], env=ENV, capture_output=True, text=True)
        self.assertEqual(helper.stdout, KEY, helper.stderr)
        # An unchanged file is not rewritten, so parallel runs never see it half written.
        before = (home / "settings.json").stat().st_mtime_ns
        os.utime(home / "settings.json", ns=(before - 10**9, before - 10**9))
        self.delegate("haiku-scout")
        self.assertEqual((home / "settings.json").stat().st_mtime_ns, before - 10**9)

    def test_key_file_override(self):
        other = self.tmp / "other key"
        other.write_text("sk-other\n", encoding="utf-8")
        (self.state / "key").unlink()
        self.events("claude-opus-5-5")
        result = self.delegate("haiku-scout", CLAUDE_DELEGATE_KEY_FILE=str(other))
        self.assertEqual(result.returncode, 0, result.stderr)
        helper = json.loads((self.state / "orchestrate-home" / "settings.json").read_text(encoding="utf-8"))["apiKeyHelper"]
        self.assertEqual(subprocess.run([SH, "-c", helper], env=ENV, capture_output=True, text=True).stdout, "sk-other")

    def test_not_configured(self):
        result = self.delegate("sonnet-ui-tester")
        self.assertEqual(result.returncode, 3)
        self.assertFalse(self.called())
        (self.state / "key").unlink()
        for args in (["opus-reviewer"], ["--check"]):
            result = self.delegate(*args)
            self.assertEqual(result.returncode, 3, args)
            self.assertFalse(self.called())
        self.assertEqual(self.delegate("no-such-role").returncode, 2)

    def test_check(self):
        self.assertEqual(self.delegate("--check").returncode, 0)
        self.assertEqual(self.delegate("--check", "sonnet-worker").returncode, 0)
        self.assertEqual(self.delegate("--check", "sonnet-ui-tester").returncode, 3)
        self.assertFalse(self.called())
        self.assertFalse((self.state / "ledger.jsonl").exists())

    def test_failures(self):
        cases = [
            (4, dict(is_error=True, result="Credit balance is too low")),
            (4, dict(is_error=True, result="API Error: 400 Your credit balance is too low to access the Anthropic API.")),
            (4, dict(is_error=True, result="API Error: 400 You have reached your specified API usage limits.")),
            (5, dict(is_error=True, result="Invalid API key · Fix external API key", api_error_status=401)),
            (5, dict(is_error=True, result="API Error: 403 permission_error", api_error_status=None)),
            (6, dict(is_error=True, result="API Error: 529 overloaded_error", api_error_status=529)),
            (6, dict(is_error=True, result="Not logged in · Please run /login")),
            (7, dict(is_error=True, subtype="error_max_turns", result="")),
            (8, dict(is_error=True, subtype="error_max_budget_usd", result="")),
        ]
        for code, result in cases:
            with self.subTest(result=result):
                (self.state / "exhausted").unlink(missing_ok=True)
                self.events("claude-opus-5-5", **result)
                run = self.delegate("sonnet-worker")
                self.assertEqual(run.returncode, code, run.stderr)
                self.assertEqual(run.stdout, "")
                self.assertTrue(self.last_line(run).startswith(f"delegate: exit={code} session=s-1 "), run.stderr)
                self.assertEqual((self.state / "exhausted").exists(), code == 4)
                row = json.loads((self.state / "ledger.jsonl").read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual(row["exit"], code)
                self.assertTrue(row["reason"], row)

    def test_no_result(self):
        result = self.delegate("sonnet-worker")
        self.assertEqual(result.returncode, 6)
        self.assertEqual(self.last_line(result), "delegate: exit=6 session= models= cost=0")
        row = json.loads((self.state / "ledger.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(row["reason"], "no result event")

    def test_helper_auth_methods_run(self):
        self.events("claude-opus-5-5")
        for method in HELPER_METHODS:
            with self.subTest(method=method):
                self.auth({**HELPER_AUTH, "authMethod": method})
                self.assertEqual(self.delegate("--check").returncode, 0)
                result = self.delegate("sonnet-worker")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.called())

    def test_budget_stop_is_not_a_turn_limit(self):
        # Exit 7 is resumed; a resumed budget stop would make the per-run cap meaningless.
        self.events("claude-opus-5-5", is_error=True, subtype="error_max_budget_usd", result="")
        result = self.delegate("sonnet-worker", CLAUDE_DELEGATE_MAX_USD="1")
        self.assertEqual(result.returncode, 8)
        self.assertTrue(self.last_line(result).startswith("delegate: exit=8 session=s-1 "))
        self.assertFalse((self.state / "exhausted").exists())
        self.events("claude-opus-5-5", is_error=True, subtype="error_max_turns", result="")
        self.assertEqual(self.delegate("sonnet-worker").returncode, 7)

    def test_login_would_win(self):
        # The init event reports apiKeyHelper even when an OAuth login is used, so only auth status counts.
        self.events("claude-opus-5-5")
        for status in (
            {**HELPER_AUTH, "authMethod": "oauth_token"},
            {**HELPER_AUTH, "authMethod": "claude.ai"},
            {**HELPER_AUTH, "apiKeySource": "ANTHROPIC_API_KEY", "authMethod": "api_key"},
            {**HELPER_AUTH, "loggedIn": False},
            {},
        ):
            with self.subTest(status=status):
                self.auth(status)
                for args in (["sonnet-worker"], ["--check"]):
                    result = self.delegate(*args)
                    self.assertEqual(result.returncode, 3, result.stderr)
                    self.assertFalse(self.called())
                    self.assertNotIn("delegate: exit=", result.stderr)
        self.assertFalse((self.state / "ledger.jsonl").exists())

    def test_exit_line_only_when_claude_ran(self):
        # The orchestrator treats a writer's tree as half finished only after a run that started.
        self.events("claude-opus-5-5", is_error=True, subtype="error_max_turns", result="")
        ran = self.delegate("sonnet-worker")
        self.assertEqual(ran.returncode, 7)
        self.assertTrue(self.last_line(ran).startswith("delegate: exit=7 "))
        (self.state / "exhausted").write_text("x\n", encoding="utf-8")
        for args in (["sonnet-worker"], ["--check"]):
            skipped = self.delegate(*args)
            self.assertEqual(skipped.returncode, 4)
            self.assertNotIn("delegate: exit=", skipped.stderr)
        self.assertFalse(self.called())

    def ledger_rows(self):
        return [json.loads(row) for row in (self.state / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]

    def marker_line(self):
        return (self.state / "exhausted").read_text(encoding="utf-8").splitlines()[0]

    def test_credit_error_reason_is_kept_and_redacted(self):
        text = "API Error: 400 Your credit balance is too low.\n\n  Key " + KEY + " was\tused"
        self.events("claude-opus-5-5", is_error=True, result=text, errors=["second  line"], api_error_status=400)
        run = self.delegate("sonnet-worker")
        self.assertEqual(run.returncode, 4, run.stderr)
        self.assertTrue(self.last_line(run).startswith("delegate: exit=4 session=s-1 "), run.stderr)
        reason = "API Error: 400 Your credit balance is too low. Key [redacted] was used second line status 400"
        self.assertEqual(self.ledger_rows()[-1]["reason"], reason)
        self.assertRegex(self.marker_line(), r"^\d{4}-\d\d-\d\dT[\d:.]+Z " + re.escape(reason) + "$")
        self.assertNotIn(KEY, run.stdout + run.stderr)
        self.assertNotIn(KEY, (self.state / "ledger.jsonl").read_text(encoding="utf-8"))
        self.assertNotIn(KEY, (self.state / "exhausted").read_text(encoding="utf-8"))
        # The next run stops early and names the stored reason on the same line.
        for args in (["sonnet-worker"], ["--check"]):
            skipped = self.delegate(*args)
            self.assertEqual(skipped.returncode, 4)
            self.assertEqual(len(skipped.stderr.strip().splitlines()), 1, skipped.stderr)
            self.assertTrue(skipped.stderr.strip().endswith("/exhausted): " + reason), skipped.stderr)
            self.assertNotIn("delegate: exit=", skipped.stderr)
        self.assertFalse(self.called())
        self.assertEqual(len(self.ledger_rows()), 1)

    def test_odd_subtype_still_writes_the_row(self):
        # A non-string subtype once crashed node, which lost the ledger row and the exit line.
        self.events("claude-opus-5-5", is_error=True, subtype=5, result="")
        run = self.delegate("sonnet-worker")
        self.assertEqual(run.returncode, 6, run.stderr)
        self.assertTrue(self.last_line(run).startswith("delegate: exit=6 session=s-1 "), run.stderr)
        self.assertEqual(self.ledger_rows()[-1]["reason"], "5")

    def test_reason_cap_keeps_characters_whole(self):
        # 299 ASCII characters, then a character outside the BMP that a UTF-16 cut would split.
        self.events("claude-opus-5-5", is_error=True, result="Credit balance is too low " + "y" * 273 + "\U0001F600" * 5)
        self.assertEqual(self.delegate("sonnet-worker").returncode, 4)
        reason = "Credit balance is too low " + "y" * 273 + "\U0001F600"
        self.assertEqual(self.ledger_rows()[-1]["reason"], reason)
        self.assertTrue(self.delegate("--check").stderr.strip().endswith("/exhausted): " + reason))

    def test_long_reason_is_capped(self):
        self.events("claude-opus-5-5", is_error=True, result="Credit balance is too low " + "y" * 1000)
        self.assertEqual(self.delegate("sonnet-worker").returncode, 4)
        reason = self.ledger_rows()[-1]["reason"]
        self.assertEqual(reason, "Credit balance is too low " + "y" * 274)
        self.assertTrue(self.marker_line().endswith(" " + reason))

    def test_old_or_odd_marker_still_stops(self):
        for content, tail in (
            ("2026-12-01T00:00:00.000Z\n", "/exhausted)"),
            ("x\n", "/exhausted)"),
            ("", "/exhausted)"),
            ("2026-12-01T00:00:00.000Z hand " + KEY + "\r\nsecond line\n", "/exhausted): hand [redacted]"),
            # dash's echo would turn these into a newline and a tab.
            ("2026-12-01T00:00:00.000Z C:\\new\\tmp\n", "/exhausted): C:\\new\\tmp"),
        ):
            with self.subTest(content=content):
                (self.state / "exhausted").write_text(content, encoding="utf-8", newline="")
                result = self.delegate("--check")
                self.assertEqual(result.returncode, 4)
                self.assertEqual(result.stderr.strip().splitlines(), [result.stderr.strip()])
                self.assertTrue(result.stderr.strip().endswith(tail), result.stderr)
                self.assertNotIn(KEY, result.stderr)
        self.assertFalse((self.state / "ledger.jsonl").exists())

    def test_credit_text_in_a_success_sets_no_marker(self):
        self.events("claude-opus-5-5", result="The log says: Your credit balance is too low. Billing fixed.")
        result = self.delegate("opus-reviewer")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.state / "exhausted").exists())

    def test_fresh_marker_skips_the_api(self):
        self.events("claude-opus-5-5", is_error=True, result="Credit balance is too low")
        self.assertEqual(self.delegate("opus-reviewer").returncode, 4)
        self.events("claude-opus-5-5")
        result = self.delegate("opus-reviewer")
        self.assertEqual(result.returncode, 4)
        self.assertFalse(self.called())
        self.assertEqual(self.delegate("--check").returncode, 4)
        now = (self.state / "exhausted").stat().st_mtime
        os.utime(self.state / "exhausted", (now - 11 * 3600, now - 11 * 3600))
        self.assertEqual(self.delegate("opus-reviewer").returncode, 4)
        self.assertFalse(self.called())
        old = now - 13 * 3600
        os.utime(self.state / "exhausted", (old, old))
        self.assertEqual(self.delegate("opus-reviewer").returncode, 0)
        self.assertTrue(self.called())


class CheckoutTests(unittest.TestCase):
    def test_lf(self):
        for name in ("snapshot.sh", "served-model.sh", "delegate.sh"):
            path = SCRIPTS / name
            self.assertTrue(path.exists(), name)
            self.assertNotIn(b"\r\n", path.read_bytes(), name)
            attr = subprocess.check_output(
                ["git", "check-attr", "eol", "--", path.relative_to(ROOT).as_posix()],
                cwd=ROOT, text=True,
            )
            self.assertTrue(attr.strip().endswith("eol: lf"), attr)


def frontmatter(path):
    return path.read_text(encoding="utf-8").split("---", 2)[1]


READ = ["Read", "Grep", "Glob", "LSP"]
BUILD = [*READ, "Edit", "Write", "Bash", "PowerShell"]
REVIEW = [*READ, "Bash", "PowerShell"]
BROWSE = [*READ, "Bash", "ToolSearch", "mcp__obscura__*", "mcp__plugin_playwright_playwright__*"]
AGENTS = {
    "fable-oracle": ("fable", "high", 40, READ),
    "opus-specialist": ("opus", "high", 120, BUILD),
    "opus-reviewer": ("opus", "high", 80, REVIEW),
    "opus-reviewer-deep": ("opus", "xhigh", 100, REVIEW),
    "sonnet-worker": ("sonnet", "medium", 80, BUILD),
    "sonnet-ui-tester": ("sonnet", "medium", 120, BROWSE),
    "haiku-scout": ("haiku", "medium", 40, READ),
}


class AgentTests(unittest.TestCase):
    def agents(self):
        return {p.stem: yaml.safe_load(frontmatter(p)) for p in (CLAUDE / "agents").glob("*.md")}

    def test_agents(self):
        # An unknown or misspelt field is ignored without an error, so check the parsed values.
        found = {}
        for stem, meta in self.agents().items():
            self.assertEqual(meta["name"], stem)
            tools = [tool.strip() for tool in meta.get("tools", "").split(",") if tool.strip()]
            found[stem] = (meta.get("model"), meta.get("effort"), meta.get("maxTurns"), tools)
        self.assertEqual(found, AGENTS)

    def test_oracle_only_omits_claude_md(self):
        omits = [name for name, meta in self.agents().items() if meta.get("omitClaudeMd")]
        self.assertEqual(omits, ["fable-oracle"])

    def test_descriptions_quoted(self):
        for path in [*(CLAUDE / "agents").glob("*.md"), *ROOT.glob("plugins/*/skills/*/SKILL.md")]:
            self.assertRegex(frontmatter(path), r'(?m)^description: ".*"$', path.name)


class SkillTests(unittest.TestCase):
    def text(self):
        return (SKILL / "SKILL.md").read_text(encoding="utf-8")

    def test_skill_limits(self):
        self.assertLessEqual(len(self.text().splitlines()), 120)
        meta = yaml.safe_load(frontmatter(SKILL / "SKILL.md"))
        # Either key would hold for one turn only and then silently revert.
        self.assertFalse({"model", "effort"} & meta.keys())

    def test_triggers(self):
        description = yaml.safe_load(frontmatter(SKILL / "SKILL.md"))["description"]
        phrases = ("orchestrate", "orkestrera", "use subagents", "använd subagenter", "kör med agenter")
        for phrase in phrases:
            self.assertIn(f"'{phrase}'", description)
        self.assertNotIn("large task", description.lower())

    def test_skill_paths(self):
        paths = set(re.findall(r"\$\{CLAUDE_SKILL_DIR\}/([\w./-]+\.(?:md|sh))", self.text()))
        expected = {
            "references/briefs.md", "references/gates.md", "references/local.md", "references/principles.md",
            "scripts/snapshot.sh", "scripts/served-model.sh", "scripts/delegate.sh",
        }
        self.assertEqual(paths, expected)
        for path in paths:
            self.assertTrue((SKILL / path).is_file(), path)

    def test_references_have_no_placeholders(self):
        # Claude Code substitutes variables in SKILL.md only.
        files = list((SKILL / "references").glob("*.md"))
        self.assertEqual(len(files), 4)
        for path in files:
            self.assertNotIn("${CLAUDE_", path.read_text(encoding="utf-8"), path.name)

    def test_roles_named(self):
        for name in AGENTS:
            self.assertIn(f"orchestrate:{name}`", self.text())
        for path in SKILL.rglob("*.md"):
            named = re.findall(r"orchestrate:([a-z][a-z-]+)", path.read_text(encoding="utf-8"))
            self.assertLessEqual(set(named), set(AGENTS), path.name)

    def test_delegate_rule_quick_lane(self):
        text = self.text()
        self.assertIn("A **delegate rule** is a rule of the user or the project that says to delegate even small changes.", text)
        quick = text.split("### Quick lane", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Under a delegate rule, `orchestrate:sonnet-worker` makes the edit", quick)
        self.assertIn("(Goal, Files, Proof)", quick)
        self.assertIn("you read its diff and run the narrowest check yourself", quick)
        self.assertIn("if it fails, resume the same worker with the failure instead of patching it yourself", quick)
        # The lane's other limits stay, and nothing forbids the worker.
        self.assertIn("--only -- <paths>", quick)
        self.assertIn("no references, skills, gates, freeze or advisor, and no plan", quick)
        self.assertNotIn("No agents", quick)
        row = next(line for line in text.splitlines() if line.startswith("| **Quick** |"))
        self.assertIn("`orchestrate:sonnet-worker` under a delegate rule", row)

    def test_delegate_rule_owner_table(self):
        step = self.text().split("## 3.", 1)[1].split("\n## ", 1)[0]
        rows = [line.split("|")[1:3] for line in step.splitlines() if line.startswith("| ")]
        mine = [part.split(" (")[0].strip() for part, owner in rows if owner.strip().startswith("You")]
        rule = next(line for line in step.splitlines() if line.startswith("Under a delegate rule"))
        moved = dict(re.findall(r'"([^"]+)" goes to `orchestrate:([a-z-]+)`', rule))
        self.assertEqual(moved, {
            "Low-risk behaviour change in one file": "sonnet-worker",
            "High risk, with a known cause and a contained fix": "opus-specialist",
        })
        self.assertEqual(sorted(mine), sorted(moved))
        self.assertIn("Deep review and the gates run as before, whoever builds.", rule)

    def test_local_model(self):
        # A local model is optional: it is routed only by the orchestrator, only when measured, and never at a gate.
        text = self.text()
        section = text.split("## Local model", 1)[1].split("\n## ", 1)[0]
        for tool in ("local_status", "local_investigate", "local_ask", "local_extract", "local_classify", "local_summarize", "local_code"):
            self.assertIn(f"`{tool}`", section)
        self.assertIn("never through an agent's brief", section)
        self.assertIn("Never in the High lane", section)
        self.assertIn("never as a reviewer or at a gate", section)
        local = (SKILL / "references" / "local.md").read_text(encoding="utf-8")
        self.assertIn("`capabilities.<category>.enabled` is `true`", local)
        self.assertIn("Never start, stop or reconfigure the local server", local)
        self.assertIn("Do not trust the result's `passed` or `summary`", local)
        self.assertIn("`git apply -R`", local)
        self.assertIn("`local: N calls, M accepted, K fell back`", local)
        self.assertIn("up to about 3 minutes", local)
        switch = local.split("## The user's switch", 1)[1].split("\n## ", 1)[0]
        for phrase in ("even when `capabilities.code.enabled` is `false`", "The measurement requirement for code is waived", "`git apply --check`", "`orchestrate:sonnet-worker`", "the never list", "stop after two fallbacks", "Local lane off", "Only the user's own words in chat", "never switches it", "is still refused"):
            self.assertIn(phrase, switch)
        self.assertIn("(code on request)", local)
        self.assertIn("switch local code or the whole local lane", section)
        never = local.split("Never route to the local model:", 1)[1].split("\n## ", 1)[0]
        for subject in ("High lane", "auth", "sessions", "cookies", "secrets", "money", "schema", "migration", "publishing", "protected", "reviewer"):
            self.assertIn(subject, never)

    def test_brief_fields(self):
        path = SKILL / "references" / "briefs.md"
        self.assertTrue(path.exists())
        template = path.read_text(encoding="utf-8").split("```")[1]
        fields = re.findall(r"(?m)^(\w+):", template)
        self.assertEqual(fields, ["Goal", "Why", "Decided", "Freedom", "Files", "Traps", "Proof", "Risk"])

    def principles(self):
        path = SKILL / "references" / "principles.md"
        self.assertTrue(path.is_file())
        return path.read_text(encoding="utf-8")

    def test_principles_stay_small(self):
        # Read on every delegating job, so its size is paid each time.
        self.assertLessEqual(len(self.principles()), 1600)

    def test_principles_triggers(self):
        text = self.principles()
        triggers = (
            "Run `git log --oneline -20 -- <files>` per part. Two or more fixes of the same behaviour in those 20 commits",
            "changes how a value or rule is computed or shown",
            "The task itself adds a state, mode or variant",
            "Never refactor existing code for this",
            "reads new external input, or fixes a check of it",
            "Sync, background writes, import, deletion, migration or backup",
            "A sweep or bulk edit",
            "A measured number",
        )
        for trigger in triggers:
            self.assertIn(trigger, text)
        instructions = (
            "under Traps", "first Proof step",
            "list in Files", "as may only read unless the Goal covers them",
            "Existing flags: keep that pattern and list under Traps every place that branches on them",
            "union variant with an exhaustive default",
            "parse and normalise it once where it enters",
            "In TypeScript: `unknown`, and no `as` before validation", "(In TypeScript: `never`)",
            "runs twice", "dedupe key", "rerunnable check script", "what limits it", "noise floor",
        )
        for instruction in instructions:
            self.assertIn(instruction, text)
        # The skill is language-agnostic: TypeScript terms only behind their label.
        for line in text.splitlines():
            if re.search(r"`(never|unknown|as)`", line):
                self.assertIn("In TypeScript: ", line)
                self.assertNotRegex(line.split("In TypeScript: ", 1)[0], r"`(never|unknown|as)`")

    def test_principles_limits(self):
        intro = self.principles().split("\n- ", 1)[0]
        self.assertIn("only when its trigger fits the part", intro)
        self.assertIn("at most 3 per brief", intro)
        self.assertIn("None when none fits", intro)
        self.assertIn("Never in the Quick lane", intro)
        self.assertIn("under Files, Traps or Proof", intro)

    def test_principles_are_read_when_delegating(self):
        build = self.text().split("## 5. Build", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Before the first delegation read `${CLAUDE_SKILL_DIR}/references/briefs.md` and `${CLAUDE_SKILL_DIR}/references/principles.md`.", build)
        quick = self.text().split("### Quick lane", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("principles", quick)
        briefs = (SKILL / "references" / "briefs.md").read_text(encoding="utf-8")
        self.assertIn("When you write Files, Traps and Proof, apply references/principles.md", briefs)
        self.assertIn("under Files, Traps or Proof", briefs)

    def test_reviewers_read_other_places_that_show_the_behaviour(self):
        for name in ("opus-reviewer", "opus-reviewer-deep"):
            line = (CLAUDE / "agents" / f"{name}.md").read_text(encoding="utf-8").splitlines()[12]
            self.assertIn("export", line, name)
            self.assertIn("user-facing text", line, name)
            self.assertIn("shown" if name.endswith("deep") else "other screens", line, name)

    def test_gate3_premise_is_a_hypothesis(self):
        gates = (SKILL / "references" / "gates.md").read_text(encoding="utf-8")
        gate = gates.split("## Gate 3: deadlock", 1)[1].split("\n## ", 1)[0]
        fields = re.findall(r"(?m)^(\w[\w ]*):", gate.split("```")[1])
        self.assertEqual(fields[fields.index("Attempts") + 1], "Premise")
        self.assertIn('Premise: <the assumption the failed attempts share, marked as a hypothesis, or "none">', gate)
        self.assertIn("Leave out your theory of the cause, or mark it as a guess.", gate)


class PackageTests(unittest.TestCase):
    def test_versions(self):
        def version(path):
            return json.loads((ROOT / "plugins" / path).read_text(encoding="utf-8"))["version"]

        self.assertEqual(version("orchestrate-claude/.claude-plugin/plugin.json"), "2.4.0")
        self.assertEqual(version("orchestrate-codex/.codex-plugin/plugin.json"), "1.3.0")

    def test_codex_principles(self):
        codex = ROOT / "plugins" / "orchestrate-codex" / "skills" / "orchestrate"
        path = codex / "references" / "principles.md"
        self.assertTrue(path.is_file())
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        claude = (SKILL / "references" / "principles.md").read_text(encoding="utf-8").replace("\r\n", "\n")
        # One wording for both editions, so they cannot drift.
        bullets = lambda t: [line for line in t.splitlines() if line.startswith("- **")]
        self.assertEqual(len(bullets(claude)), 6)
        self.assertEqual(bullets(text), bullets(claude))
        self.assertEqual(text.split("\n- **", 1)[1], claude.split("\n- **", 1)[1])
        intro = lambda t: t.split("\n- **", 1)[0]
        self.assertEqual(intro(text), intro(claude).replace("Never in the Quick lane.", "Inline work gets them only in its review brief."))
        self.assertNotEqual(intro(text), intro(claude))
        # Codex reads it on every delegating job; its intro is 23 characters longer than Claude's.
        self.assertLessEqual(len(text), 1650)
        self.assertNotIn("${", text)
        brief = (codex / "SKILL.md").read_text(encoding="utf-8").split("## 2. Write the brief", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`references/principles.md`", brief)
        self.assertIn("at most 3", brief)

    def test_codex_reviewer_rules(self):
        text = (ROOT / "plugins" / "orchestrate-codex" / "skills" / "orchestrate" / "SKILL.md").read_text(encoding="utf-8")
        row = next(line for line in text.splitlines() if line.startswith("| Judgment"))
        self.assertNotIn("or you", row)
        self.assertIn("astra_reviewer", row)
        close = text.split("## 4. Close", 1)[1]
        self.assertIn("built by subagents", close)
        self.assertIn("sandbox refuses `git commit`", close)
        self.assertIn("`git log -1`", close)
        self.assertIn("treat it as refused", close)

    def test_codex_profile(self):
        found = {}
        for path in (ROOT / "plugins" / "orchestrate-codex" / "agents").glob("*.toml"):
            meta = tomllib.loads(path.read_text(encoding="utf-8"))
            found[meta["name"]] = (meta["model"], meta["model_reasoning_effort"])
        self.assertEqual(found, {
            "luna_scout": ("gpt-6-luna", "low"),
            "sol_worker": ("gpt-6.2-sol", "medium"),
            "astra_reviewer": ("gpt-6.3-astra", "high"),
        })

    def test_codex_reviewer_reads_other_places_that_show_the_behaviour(self):
        path = ROOT / "plugins" / "orchestrate-codex" / "agents" / "astra-reviewer.toml"
        work = tomllib.loads(path.read_text(encoding="utf-8"))["developer_instructions"]
        step = next(line for line in work.splitlines() if line.startswith("2. "))
        self.assertIn("exports", step)
        self.assertIn("user-facing text", step)
        attack = next(line for line in work.splitlines() if line.startswith("4. "))
        self.assertIn("old saved data, a step run twice or stopped halfway", attack)

    def test_codex_triggers_survive_truncation(self):
        # With many skills installed, Codex cuts each description to about 110 characters.
        path = ROOT / "plugins" / "orchestrate-codex" / "skills" / "orchestrate" / "SKILL.md"
        shown = yaml.safe_load(frontmatter(path))["description"][:100]
        for word in ("orkestrera", "orchestrate", "spawn subagents", "use subagents", "delegate this"):
            self.assertIn(f"'{word}'", shown)

    def test_no_root_copy(self):
        self.assertFalse((ROOT / "skills").exists())

    def test_public_hygiene(self):
        listed = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=ROOT, text=True, encoding="utf-8",
        )
        private = re.compile(r"[A-Za-z]:[\/]+Users[\/]|/c/Users/\w|[\w.+-]+@[\w-]+\.[A-Za-z]{2,}")
        for name in filter(None, listed.split("\0")):
            path = ROOT / name
            if path.is_file():
                self.assertNotRegex(path.read_text(encoding="utf-8"), private, name)


class ProcedureTests(TempCase):
    """Run the commands the skill tells the orchestrator to run, in a real repository."""

    def setUp(self):
        super().setUp()
        self.sh("git init -q && git config core.autocrlf false && git config commit.gpgsign false")
        self.sh("git config user.name t && git config user.email t@localhost")

    def sh(self, command):
        result = subprocess.run(
            [SH, "-c", command], cwd=self.tmp, env=ENV, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def write(self, name, text="content\n"):
        (self.tmp / name).write_text(text, encoding="utf-8")

    def procedure(self):
        gates = (SKILL / "references" / "gates.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```sh\n(.*?)```", gates.split("## Frozen diff", 1)[1], re.S)
        self.assertEqual(len(blocks), 3, "expected blocks that list paths, write the diff and commit")
        return [re.sub(r"(?m)^\s+", "", block) for block in blocks]

    def record_base(self):
        skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        command = re.search(r"`(git rev-parse -q --verify HEAD[^`]*)`", skill)
        self.assertIsNotNone(command, "step 1 records no base")
        return self.sh(command.group(1))

    def freeze(self, base):
        list_paths, write_diff, _ = self.procedure()
        paths = sorted(set(self.sh(list_paths).splitlines()))
        snapshot = self.run_script("snapshot.sh", *paths)
        self.assertEqual(snapshot.returncode, 0, snapshot.stderr)
        command = write_diff.replace("<base>", base).replace("<id>", snapshot.stdout.strip())
        self.assertNotIn("<file>", command, "the diff must land inside the repository, where agents can read it")
        self.sh(command)
        frozen = self.tmp / ".orchestrate-review" / "review.diff"
        self.assertTrue(frozen.is_file())
        self.assertEqual(sorted(set(self.sh(list_paths).splitlines())), paths, "the diff file entered the job")
        return paths, frozen.read_text(encoding="utf-8")

    def test_diff_covers_work_committed_during_the_job(self):
        self.write("old")
        self.sh("git add old && git commit -qm base")
        base = self.record_base()
        self.sh("git mv old moved && git commit -qm 'committed during the job'")
        self.write("later")
        paths, diff = self.freeze(base)
        self.assertEqual(paths, ["later"])
        for name in ("old", "moved", "later"):
            self.assertIn(name, diff)

    def test_paths_unquoted_and_both_sides_of_rename(self):
        self.write("gammal")
        self.sh("git add gammal && git commit -qm base")
        base = self.record_base()
        self.sh("git mv gammal ny")
        self.write("räksmörgås fil.txt")
        paths, _ = self.freeze(base)
        self.assertEqual(paths, ["gammal", "ny", "räksmörgås fil.txt"])

    def test_file_removed_by_a_fix_drops_out(self):
        self.write("kept")
        self.sh("git add kept && git commit -qm base")
        base = self.record_base()
        self.write("kept", "changed\n")
        self.write("temporary")
        self.assertEqual(self.freeze(base)[0], ["kept", "temporary"])
        (self.tmp / "temporary").unlink()
        self.assertEqual(self.freeze(base)[0], ["kept"])

    def test_procedure_without_commits(self):
        self.write("first")
        paths, diff = self.freeze(self.record_base())
        self.assertEqual(paths, ["first"])
        self.assertIn("first", diff)

    def commit_reviewed(self, paths):
        command = self.procedure()[2].replace("<paths>", " ".join(shlex.quote(p) for p in paths))
        return self.sh(command.replace("<message>", "reviewed")).splitlines()[-1]

    def test_commit_takes_only_reviewed_paths(self):
        for name in ("edit", "delete", "rename me"):
            self.write(name)
        self.sh("git add -A && git commit -qm base")
        self.write("edit", "changed\n")
        (self.tmp / "delete").unlink()
        self.sh("git mv 'rename me' renamed")
        self.write("ny fil.txt")
        self.write("todo.txt")
        self.sh("git add todo.txt")  # the user's own staged file
        paths = ["delete", "edit", "ny fil.txt", "rename me", "renamed"]
        approved = self.run_script("snapshot.sh", *paths).stdout.strip()
        self.assertEqual(self.commit_reviewed(paths), approved)
        self.assertEqual(self.sh("git diff --cached --name-only"), "todo.txt")

    def test_commit_without_earlier_commits(self):
        self.write("first")
        approved = self.run_script("snapshot.sh", "first").stdout.strip()
        self.assertEqual(self.commit_reviewed(["first"]), approved)

    def test_quick_lane_sees_the_users_unfinished_edit(self):
        self.write("page.txt")
        self.sh("git add page.txt && git commit -qm base")
        self.write("page.txt", "the user's unfinished edit\n")
        skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        quick = skill.split("### Quick lane", 1)[1].split("\n## ", 1)[0]
        check = re.search(r"`(git status [^`]*<paths>)`", quick)
        self.assertIsNotNone(check, "the quick lane never looks for existing changes")
        self.assertIn("page.txt", self.sh(check.group(1).replace("<paths>", "page.txt")))

    def test_cleanup_leaves_nothing_visible(self):
        skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        command = re.search(r"`(rm [^`]*orchestrate-review[^`]*)`", skill).group(1)
        self.sh(command)  # nothing was frozen: still no error
        folder = self.tmp / ".orchestrate-review"
        folder.mkdir()
        for name in (".gitignore", "review.diff", "packet.md"):
            (folder / name).write_text("*\n", encoding="utf-8")
        self.sh(command)
        self.assertFalse(folder.exists())
