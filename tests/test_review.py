import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import review_macos as launcher
from review_settings import session_settings


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "saved-home"
        self.source = self.root / "checkout"
        self.snapshot = self.root / "résumé"
        for directory in (self.home, self.source, self.snapshot):
            directory.mkdir(mode=0o700)
        self.example = self.snapshot / "review-0001.txt"
        self.example.write_text("approved text")
        self.source_probe = self.source / "original.txt"
        self.source_probe.write_text("source fixture")
        # Isolate Git config and discovery from the machine running the tests.
        self.enter_env = mock.patch.dict(os.environ, {"HOME": str(self.home),
                                                     "PATH": os.defpath}, clear=True)
        self.enter_env.start()
        self.addCleanup(self.enter_env.stop)

    def git(self, *args):
        subprocess.run(["git", *map(str, args)], cwd=self.source, check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class GitAndSnapshotTests(Fixture):
    def test_non_git_source(self):
        self.assertEqual(launcher.checkout_paths(self.source), ((self.source,), ()))

    def test_separate_git_dir_and_linked_worktree(self):
        metadata = self.root / "external-git"
        self.git("init", "-q", "--separate-git-dir", metadata, self.source)
        protected, probes = launcher.checkout_paths(self.source)
        self.assertIn(metadata, protected)
        self.assertIn(metadata / "HEAD", probes)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "fixture")
        linked = self.root / "linked"
        self.git("worktree", "add", "--detach", linked)
        protected, probes = launcher.checkout_paths(linked)
        self.assertIn(metadata, protected)
        self.assertIn(metadata / "config", probes)
        self.assertTrue(any(p.name == "HEAD" and p.parent.parent == metadata / "worktrees"
                            for p in probes))

    def test_environment_selected_repository_is_refused(self):
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: str(self.root)}):
                with self.assertRaisesRegex(ValueError, "Git environment"):
                    launcher.checkout_paths(self.source)

    def test_injected_git_config_does_not_block_standard_checkouts(self):
        self.git("init", "-q")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1",
                                          "GIT_CONFIG_KEY_0": "credential.helper",
                                          "GIT_CONFIG_VALUE_0": ""}):
            protected, probes = launcher.checkout_paths(self.source)
            self.assertIn(self.source / ".git", protected)
            self.assertIn(self.source / ".git/HEAD", probes)
            self.assertNotIn("GIT_CONFIG_COUNT", launcher.child_environment())

    def test_broken_git_pointer_is_not_treated_as_plain_directory(self):
        (self.source / ".git").write_text("gitdir: missing\n")
        with self.assertRaises(ValueError):
            launcher.checkout_paths(self.source)

    def test_snapshot_rejects_linked_input_and_saved_state_overlap(self):
        self.assertEqual(launcher.snapshot_inputs(self.snapshot, [self.source]), [self.example])
        extra = self.snapshot / "review-0002.txt"
        extra.symlink_to(self.source_probe)
        with self.assertRaises(ValueError):
            launcher.snapshot_inputs(self.snapshot, [self.source])
        extra.unlink()
        os.link(self.source_probe, extra)
        with self.assertRaises(ValueError):
            launcher.snapshot_inputs(self.snapshot, [self.source])
        extra.unlink()
        with self.assertRaises(ValueError):
            launcher.snapshot_inputs(self.snapshot, [self.root])


class PolicyTests(Fixture):
    @unittest.skipUnless(sys.platform == "darwin", "requires the macOS launcher")
    def test_utf8_prompt_in_ascii_locale(self):
        prompt = self.root / "prompt.txt"
        prompt.write_text("Review résumé ✓", encoding="utf-8")
        # Start the interpreter in the C locale and intercept the model submission.
        driver = """
import json
import review_macos
from unittest.mock import patch
with patch.object(review_macos, "review", return_value=0) as review:
    status = review_macos.main()
    if review.called:
        print(json.dumps(review.call_args.args[-1]))
    raise SystemExit(status)
"""
        run = subprocess.run(
            [sys.executable, "-B", "-X", "utf8=0", "-c", driver, "--source", self.source,
             "--source-probe", self.source_probe, "--snapshot", self.root, "--prompt-file", prompt],
            cwd=SCRIPTS, env=dict(os.environ, LC_ALL="C", PYTHONCOERCECLOCALE="0"),
            capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), "Review résumé ✓")

    def test_effective_policy_preserves_saved_restrictions(self):
        local = self.home / ".gemini/antigravity-cli/settings.json"
        shared = self.home / ".gemini/config/config.json"
        for path, data in ((local, {"permissions": {"ask": ["a"], "allow": ["command(*)"]}}),
                           (shared, {"userSettings": {"globalPermissionGrants": {"deny": ["b"]}}})):
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(data))
        policy = json.loads(session_settings(self.home))
        self.assertFalse(policy["allowNonWorkspaceAccess"])
        self.assertEqual(policy["permissions"]["ask"], ["a"])
        self.assertEqual(set(policy["permissions"]["deny"]),
                         {"command(*)", "mcp(*)", "read_url(*)", "execute_url(*)",
                          "download_url(*)", "write_file(*)", "b"})
        self.assertNotIn("allow", policy["permissions"])

    def test_attached_resources_block_policy_creation(self):
        project = self.home / ".gemini/config/projects/default-cli-project.json"
        project.parent.mkdir(parents=True)
        for resources in (None, {}, [], {"example": "resource"}, ["resource"], False):
            with self.subTest(resources=resources):
                project.write_text(json.dumps({"projectResources": resources}))
                run = subprocess.run([sys.executable, "-B", SCRIPTS / "review_settings.py"],
                                     capture_output=True, text=True)
                if resources in (None, {}, []):
                    self.assertEqual(run.returncode, 0, run.stderr)
                else:
                    self.assertNotEqual(run.returncode, 0)
                    self.assertEqual(run.stdout, "")

    def test_unsupported_platform_stops_before_review(self):
        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(
            launcher, "review"
        ) as review, mock.patch.object(sys, "argv", [
            "launcher", "--source", ".", "--source-probe", "missing",
            "--prompt-file", "missing", "--snapshot", "missing",
        ]), mock.patch("sys.stderr"):
            self.assertEqual(launcher.main(), 1)
            review.assert_not_called()

    def test_documented_review_examples_use_the_guarded_launcher(self):
        skill = (SCRIPTS.parent / "SKILL.md").read_text()
        examples = re.findall(r"```(?:bash|sh)\n(.*?)\n```", skill, re.S)
        self.assertTrue(any("scripts/review_macos.py" in example for example in examples))
        for example in examples:
            self.assertNotRegex(example, r"(?m)^\s*(?:exec\s+)?agy(?:\s|$)")

    def test_sign_in_symlink_is_rejected(self):
        original = self.home / launcher.SIGN_IN_FILES[0]
        original.parent.mkdir(parents=True)
        original.symlink_to(self.source_probe)
        with self.assertRaises(ValueError):
            launcher.link_sign_in(self.home, self.root / "session")


class ReviewResultTests(unittest.TestCase):
    def test_invalid_result_is_incomplete(self):
        for output in ("invalid JSON", "[]", '{"status":"ERROR","response":"failed"}',
                       '{"status":"SUCCESS"}', '{"status":"SUCCESS","response":null}',
                       json.dumps({"status": "SUCCESS", "response": " \t\n"})):
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, "Review incomplete"):
                launcher.validate_review_output(output)


@unittest.skipUnless(sys.platform == "darwin", "requires the macOS sandbox")
class SandboxTests(Fixture):
    def run_fixture_launcher(self, output, *, model=launcher.MODEL, review_exit_code=0,
                             model_exit_code=0, model_stderr="", expect_model_lookup=True):
        cli = self.home / ".local/bin/agy"
        cli.parent.mkdir(parents=True)
        cli.symlink_to("/bin/cat")
        login = self.home / "Library/Keychains/login.keychain-db"
        login.parent.mkdir(parents=True)
        login.write_text("keychain fixture")
        saved = self.home / ".gemini/antigravity-cli/settings.json"
        saved.parent.mkdir(parents=True)
        saved.write_text('{"permissions": {"ask": ["saved-rule"]}}')
        original_run = subprocess.run
        sessions = []
        prompt = self.root / "prompt.txt"
        private_marker = "private-review-marker-0123"
        prompt.write_text(f"Review {self.example.name}\nContext: {private_marker} ✓")
        original_inputs = set(self.snapshot.iterdir())

        def fixture_run(command, **kwargs):
            self.assertNotIn(private_marker, " ".join(map(str, command)))
            # Substitute only external authentication and model service behavior.
            # The launcher still executes its actual OS boundary checks.
            if command[0] == launcher.SANDBOX:
                if command[3] == launcher.KEYCHAIN_HELPER:
                    session_login = Path(kwargs["env"]["HOME"]) / "Library/Keychains/login.keychain-db"
                    self.assertTrue(session_login.is_symlink())
                    self.assertEqual(session_login.resolve(), login)
                    return subprocess.CompletedProcess(command, 0, json.dumps(str(session_login)), "")
                if command[3] == str(cli.resolve()):
                    session = Path(kwargs["env"]["HOME"])
                    self.assertNotEqual(session, self.home)
                    self.assertTrue(session.is_dir())
                    self.assertEqual(kwargs["cwd"], self.snapshot)
                    settings = json.loads(command[command.index("--settings") + 1])
                    self.assertIn("saved-rule", settings["permissions"]["ask"])
                    if command[-1] == "models":
                        sessions.append(session)
                        return subprocess.CompletedProcess(command, model_exit_code, model, model_stderr)
                    self.assertEqual(session, sessions[-1])
                    self.assertIn("--sandbox", command)
                    self.assertEqual(model_exit_code, 0)
                    self.assertEqual(model, launcher.MODEL)
                    instruction = command[command.index("-p") + 1]
                    brief, = re.findall(r"review-[0-9]{4,}\.txt", instruction)
                    self.assertNotIn(self.snapshot / brief, original_inputs)
                    content = original_run([*command[:4], brief], **kwargs)
                    self.assertEqual(content.returncode, 0, content.stderr)
                    self.assertEqual(content.stdout, prompt.read_text())
                    return subprocess.CompletedProcess(command, review_exit_code, output)
            return original_run(command, **kwargs)

        argv = ["launcher", "--source", str(self.source), "--source-probe", str(self.source_probe),
                "--snapshot", str(self.snapshot), "--prompt-file", str(prompt)]
        with mock.patch.object(subprocess, "run", side_effect=fixture_run), mock.patch.object(
            sys, "argv", argv
        ), mock.patch("sys.stdout", new_callable=io.StringIO) as stdout, mock.patch(
            "sys.stderr", new_callable=io.StringIO
        ) as stderr:
            code = launcher.main()
        self.assertEqual(len(sessions), int(expect_model_lookup), stderr.getvalue())
        for session in sessions:
            self.assertFalse(session.exists())
        self.assertEqual(set(self.snapshot.iterdir()), original_inputs)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_success_with_empty_response_is_incomplete(self):
        output = '{"status":"SUCCESS","response":""}\n'
        code, stdout, stderr = self.run_fixture_launcher(output)
        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, output)
        self.assertIn("Review incomplete. Antigravity returned no review response.", stderr)

    def test_launcher_returns_successful_review(self):
        output = '{"status":"SUCCESS","response":"No actionable findings."}\n'
        self.assertEqual(self.run_fixture_launcher(output), (0, output, ""))

    def test_launcher_preserves_nonzero_exit_with_non_json_output(self):
        output = "Review request failed.\n"
        self.assertEqual(self.run_fixture_launcher(output, review_exit_code=23), (23, output, ""))

    def test_launcher_cleans_session_if_model_is_missing(self):
        code, stdout, stderr = self.run_fixture_launcher("", model="other-model")
        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertIn(f"did not list {launcher.MODEL}", stderr)

    def test_model_lookup_failure_reports_safe_diagnostic(self):
        code, stdout, stderr = self.run_fixture_launcher(
            "", model_exit_code=23, model_stderr="Unauthenticated: private-account-marker")
        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertIn("model lookup failed (exit 23)", stderr)
        self.assertIn("sign-in", stderr)
        self.assertNotIn("private-account-marker", stderr)

    def test_unreadable_second_input_stops_before_model_lookup(self):
        second = self.snapshot / "review-0002.txt"
        second.write_text("fixture")
        second.chmod(0)
        code, stdout, stderr = self.run_fixture_launcher("", expect_model_lookup=False)
        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertIn(f"Cannot read {second.name}", stderr)

    def test_private_brief_preserves_existing_snapshot_files(self):
        occupied = self.snapshot / "review-0000.txt"
        occupied.write_text("approved second file")
        output = '{"status":"SUCCESS","response":"Reviewed."}'
        self.assertEqual(self.run_fixture_launcher(output), (0, output, ""))
        self.assertEqual(occupied.read_text(), "approved second file")

    def test_native_boundary_with_disposable_sign_in_and_history(self):
        session = self.root / "session"
        scratch = self.root / "scratch"
        for path in (session, scratch):
            path.mkdir(mode=0o700)
        originals = [self.home / relative for relative in launcher.SIGN_IN_FILES]
        for path in originals:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("sign-in fixture")
        credentials = launcher.link_sign_in(self.home, session)
        state = originals[0].parent
        history = state / "conversations" / "old.txt"
        history.parent.mkdir()
        history.write_text("history fixture")
        logs = state / "cli.log"
        logs.write_text("log fixture")
        keychain = self.home / "Library/Keychains"
        keychain.mkdir()
        login = keychain / "login.keychain-db"
        login.write_text("keychain fixture")
        self.git("init", "-q")
        protected, git_probes = launcher.checkout_paths(self.source)
        # cat stands in for the trusted native CLI. No model or Keychain call is made.
        agy = Path("/bin/cat")
        profile = self.root / "policy.sb"
        rules = launcher.sandbox_profile(session, scratch, agy, self.snapshot, protected,
                                        keychain, credentials)
        profile.write_text(rules)

        def run(*args):
            return subprocess.run([launcher.SANDBOX, "-f", profile, *args], cwd=self.snapshot,
                                  env=dict(launcher.child_environment(), HOME=str(session),
                                           TMPDIR=str(scratch)), capture_output=True, text=True)

        python = str(Path(sys.executable).resolve())
        startup = run(python, "-c", "pass")
        self.assertEqual(startup.returncode, 0, startup.stderr)
        launcher.verify_boundary(run, [self.example], [self.source, self.source_probe, *git_probes,
                                                     login, state, history, logs, *originals, profile])
        check = run(python, "-c", "import sys; open(sys.argv[1],'w').write('ok')", scratch / "new")
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertEqual((scratch / "new").read_text(), "ok")
        for path in [history, logs, *originals]:
            # Open without truncation so even an unexpected grant preserves the fixture.
            check = run(python, "-c", "import os, sys\ntry: os.close(os.open(sys.argv[1],os.O_WRONLY))"
                        "\nexcept OSError as e: sys.exit(0 if e.errno in (1,13) else 2)\nsys.exit(1)", path)
            self.assertEqual(check.returncode, 0, str(path.name))
        profile.write_text(rules + "(deny process-exec)\n" + launcher.path_rule(
            "allow process-exec", agy, Path(launcher.KEYCHAIN_HELPER), match="literal") + "\n")
        for relative in launcher.SIGN_IN_FILES:
            check = run(agy, session / relative)
            self.assertEqual(check.returncode, 0, check.stderr)
            self.assertEqual(check.stdout, "sign-in fixture")
        self.assertEqual(run(agy, self.example).stdout, "approved text")
        for path in (history, logs, self.source_probe, login, profile):
            check = run(agy, path)
            self.assertNotEqual(check.returncode, 0)
            self.assertEqual(check.stdout, "")
        self.assertIn("Operation not permitted", run("/bin/sh", "-c", "exit 0").stderr)


if __name__ == "__main__":
    unittest.main()
