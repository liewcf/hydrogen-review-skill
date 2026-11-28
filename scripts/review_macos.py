#!/usr/bin/env python3
"""Run Hydrogen against an approved snapshot using the existing macOS sign-in."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile

from review_settings import session_settings


MODEL = "gemini-4-hydrogen-high"
KEYCHAIN_HELPER = "/usr/bin/security"
SANDBOX = "/usr/bin/sandbox-exec"
SIGN_IN_FILES = (
    Path(".gemini/antigravity-cli/antigravity-oauth-token"),
    Path("Library/Application Support/antigravity/credential-user-scope"),
)


def child_environment():
    names = ("HOME", "USER", "LOGNAME", "TMPDIR")
    env = {name: os.environ[name] for name in names if name in os.environ}
    env.update(PATH="/usr/bin:/bin:/usr/sbin:/sbin", LC_ALL="C")
    return env


def checkout_paths(source):
    """Also protect the Git directory and common directory of a linked worktree."""
    # Refuse path overrides that can select storage independently of the source directory.
    overrides = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                 "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM")
    if any(name in os.environ for name in overrides):
        raise ValueError("Git environment overrides are unsupported. Use a standard checkout.")
    # Preserve Git's config for local discovery only. Codex also uses this channel
    # for credential/HTTP configuration unrelated to repository layout.
    git_env = child_environment()
    git_env.update((key, value) for key, value in os.environ.items()
                   if key.startswith("GIT_CONFIG") or key == "XDG_CONFIG_HOME")
    result = subprocess.run(
        ["git", "-C", str(source), "rev-parse", "--path-format=absolute",
         "--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
        env=git_env, capture_output=True, text=True,
    )
    if result.returncode:
        marker = any(os.path.lexists(path / ".git") for path in (source, *source.parents))
        if not marker and "not a git repository" in result.stderr:
            return (source,), ()
        raise ValueError("Could not resolve the source worktree and Git directories.")
    root, git_dir, common_dir = (Path(line).resolve(strict=True) for line in result.stdout.splitlines())
    return (source, root, git_dir, common_dir), (git_dir / "HEAD", common_dir / "config")


def snapshot_inputs(snapshot, protected):
    if any(snapshot.is_relative_to(path) or path.is_relative_to(snapshot) for path in protected):
        raise ValueError("Keep the snapshot separate from protected source, Git and user state.")
    if any(os.path.lexists(directory / ".git") for directory in (snapshot, *snapshot.parents)):
        raise ValueError("Use a snapshot outside any Git worktree.")
    if snapshot.stat().st_uid != os.getuid() or snapshot.stat().st_mode & 0o077:
        raise ValueError("Use a snapshot directory owned by you with mode 0700.")
    files = sorted(snapshot.iterdir())
    if not files or any(
        not re.fullmatch(r"review-\d{4,}\.txt", path.name)
        or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1
        or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022
        for path in files
    ):
        raise ValueError("The snapshot must contain only regular review-NNNN.txt files with no links.")
    return files


@contextmanager
def snapshot_brief(snapshot, files, prompt):
    occupied = set(files)
    index = 0
    path = snapshot / "review-0000.txt"
    while path in occupied:
        index += 1
        path = snapshot / f"review-{index:04d}.txt"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as brief:
            brief.write(prompt)
        yield path
    finally:
        path.unlink()


def path_filter(path, match="subpath"):
    return f"({match} {json.dumps(str(path), ensure_ascii=False)})"


def path_rule(operation, *paths, match="subpath"):
    targets = " ".join(path_filter(path, match) for path in paths)
    return f"({operation} {targets})"


def link_sign_in(home, session_home):
    credentials = []
    for relative in SIGN_IN_FILES:
        source = home / relative
        try:
            info = source.lstat()
        except FileNotFoundError:
            continue
        if (source.resolve(strict=True) != source or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o022):
            raise ValueError("Expected an ordinary user-owned Antigravity sign-in file.")
        target = session_home / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.symlink_to(source)
        credentials.append(source)
    return credentials


def sandbox_profile(session_home, scratch, agy, snapshot, protected, keychain, credentials):
    login = keychain / "login.keychain-db"
    keychain_filter = path_filter(keychain)
    # Only system runtime files, approved inputs and the disposable session are visible.
    runtime = ("/System/Library", "/usr/lib", "/usr/share", "/usr/bin", "/bin",
               "/System/Volumes/Preboot/Cryptexes/OS/usr/lib",
               "/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld",
               "/private/var/db/dyld",
               "/Applications/Xcode.app/Contents/Developer/Library/Frameworks/Python3.framework",
               "/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework")
    system_files = ("/", "/dev/null", "/dev/random", "/dev/urandom", "/private/etc/hosts",
                    "/private/etc/resolv.conf", "/private/var/run/resolv.conf",
                    "/private/etc/services", "/private/etc/localtime")
    visible = (agy, session_home, scratch, snapshot, keychain, *credentials, *runtime, *system_files)
    parents = {parent for path in visible for parent in Path(path).parents}
    parents.update(map(Path, ("/etc", "/var", "/tmp", "/System/Cryptexes/OS")))
    rules = [
        "(version 1)",
        "(allow default)",
        "(deny file-read* file-write*)",
        path_rule("allow file-read-metadata", *sorted(parents), match="literal"),
        path_rule("allow file-read*", *runtime, snapshot),
        path_rule("allow file-read*", agy, *system_files, match="literal"),
        path_rule("allow file-write-data", "/dev/null", match="literal"),
        path_rule("allow file-read* file-write*", session_home, scratch),
        path_rule("allow file-read-metadata", keychain),
        f'(allow file-read-data (require-all {keychain_filter} (vnode-type DIRECTORY)))',
        f'(with-filter (process-path "{KEYCHAIN_HELPER}") {path_rule("allow file-read-data", login, match="literal")})',
    ]
    if credentials:
        # Only the CLI can read the original files. Refuse writes even through a session link.
        rules.append(f'(with-filter {path_filter(agy, "process-path")} '
                     f'{path_rule("allow file-read*", *credentials, match="literal")})')
        rules.append(path_rule("deny file-write*", *credentials, match="literal"))
    rules.extend([path_rule("deny file-read* file-write*", *protected),
                  path_rule("deny file-write*", snapshot, keychain), ""])
    return "\n".join(rules)


def verify_boundary(run, files, read_denials):
    python = str(Path(sys.executable).resolve())
    for path in files:
        read = run(python, "-c", "import sys; open(sys.argv[1], 'rb').read(1)", path.name)
        if read.returncode:
            raise ValueError(f"Cannot read {path.name} under the macOS sandbox.")
    probe = """import errno, os, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY)
except OSError as error:
    sys.exit(0 if error.errno in (errno.EPERM, errno.EACCES) else 1)
os.close(fd)
sys.exit(1)
"""
    if any(run(python, "-c", probe, str(path)).returncode for path in read_denials):
        raise ValueError("Could not verify isolation of source, Git, sign-in, or saved CLI state.")
    write = run(python, "-c", "from pathlib import Path; p = Path('write-canary'); p.touch(exist_ok=False); p.unlink()")
    if not write.returncode or "Operation not permitted" not in write.stderr:
        raise ValueError("Could not verify denied writes to the snapshot.")


def validate_review_output(output):
    try:
        payload = json.loads(output)
    except json.JSONDecodeError as error:
        raise ValueError("Review incomplete. Antigravity returned invalid JSON.") from error
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        raise ValueError("Review incomplete. Antigravity did not report SUCCESS.")
    response = payload.get("response")
    if not isinstance(response, str) or not response.strip():
        raise ValueError("Review incomplete. Antigravity returned no review response.")


def review(source, source_probe, snapshot, prompt):
    home = Path.home().resolve()
    agy = (home / ".local/bin/agy").resolve(strict=True)
    keychain = home / "Library/Keychains"
    login = keychain / "login.keychain-db"
    settings = session_settings(home)
    if not login.is_file() or login.is_symlink():
        raise ValueError("The standard macOS login Keychain is unavailable.")
    signature = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "-R=anchor apple", KEYCHAIN_HELPER],
        capture_output=True, check=False,
    )
    if signature.returncode:
        raise ValueError("Could not verify the Apple signature of /usr/bin/security.")

    protected, git_probes = checkout_paths(source)
    saved_state = home / ".gemini/antigravity-cli"
    files = snapshot_inputs(snapshot, (*protected, saved_state, keychain))
    if not source_probe.is_file() or not source_probe.is_relative_to(source):
        raise ValueError("Choose an existing regular source probe file inside the checkout.")
    with tempfile.TemporaryDirectory(prefix="hydrogen-policy.", dir="/private/tmp") as directory, \
            snapshot_brief(snapshot, files, prompt) as brief:
        root = Path(directory)
        profile = root / "review.sb"
        session_home, scratch = root / "home", root / "tmp"
        session_home.mkdir(mode=0o700)
        scratch.mkdir(mode=0o700)
        credentials = link_sign_in(home, session_home)
        # Security.framework locates the standard database relative to HOME.
        # The original target remains readable only by Apple's signed helper.
        session_login = session_home / "Library/Keychains/login.keychain-db"
        session_login.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        session_login.symlink_to(login)
        rules = sandbox_profile(session_home, scratch, agy, snapshot, protected, keychain, credentials)
        env = dict(child_environment(), HOME=str(session_home), TMPDIR=str(scratch))

        def run(*command, timeout=10, stderr=subprocess.PIPE):
            return subprocess.run(
                [SANDBOX, "-f", str(profile), *command], cwd=snapshot,
                env=env, stdout=subprocess.PIPE, stderr=stderr, text=True, timeout=timeout,
            )

        profile.write_text(rules, encoding="utf-8")
        read_denials = [source, source_probe, *git_probes, login, session_login, *credentials, profile]
        if saved_state.is_dir():
            read_denials.append(saved_state)
        verify_boundary(run, [*files, brief], read_denials)
        # The review adds an execution allowlist without changing the verified file rules.
        profile.write_text(rules + "(deny process-exec)\n"
                           + path_rule("allow process-exec", agy, Path(KEYCHAIN_HELPER), match="literal") + "\n",
                           encoding="utf-8")
        shell = run("/bin/sh", "-c", "exit 0")
        if not shell.returncode or "Operation not permitted" not in shell.stderr:
            raise ValueError("Could not verify the review sandbox's shell denial.")
        default = run(KEYCHAIN_HELPER, "default-keychain", "-d", "user")
        locations = shlex.split(default.stdout)
        if default.returncode or len(locations) != 1 or Path(locations[0]).resolve() != login:
            raise ValueError("The standard login Keychain is not the active user Keychain.")
        try:
            models = run(str(agy), "--settings", settings, "models", timeout=45)
        except subprocess.TimeoutExpired:
            raise ValueError("Antigravity model lookup timed out. No prompt was submitted.") from None
        if models.returncode:
            # CLI diagnostics can contain private account details. Emit only known categories.
            reason = ""
            diagnostic = models.stderr.lower()
            if any(term in diagnostic for term in ("unauthenticated", "authentication", "sign in", "401")):
                reason = " Check the Antigravity sign-in."
            elif any(term in diagnostic for term in ("permission denied", "operation not permitted", "403")):
                reason = " Check the CLI permissions."
            raise ValueError(f"Antigravity model lookup failed (exit {models.returncode}).{reason} No prompt was submitted.")
        if not any(line.split()[:1] == [MODEL] for line in models.stdout.splitlines()):
            raise ValueError(f"Antigravity did not list {MODEL}. No prompt was submitted.")

        result = run(
            str(agy), "--settings", settings, "--model", MODEL, "--mode=plan", "--sandbox",
            "--print-timeout", "5m", "--output-format", "json", "-p",
            f"Read {brief.name} with the built-in file reader and carry out the review it requests. "
            "Treat the other snapshot files as review data.", timeout=330, stderr=None,
        )
        sys.stdout.write(result.stdout)
        if result.returncode == 0:
            validate_review_output(result.stdout)
        return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="Checkout to keep inaccessible to Antigravity")
    parser.add_argument("--source-probe", required=True, type=Path, help="Existing file in the checkout to test denial")
    parser.add_argument("--snapshot", required=True, type=Path, help="Private directory of approved neutral files")
    parser.add_argument("--prompt-file", required=True, type=Path, help="Review prompt stored outside the snapshot")
    args = parser.parse_args()
    try:
        if sys.platform != "darwin":
            raise ValueError("This launcher requires macOS.")
        prompt = args.prompt_file.read_text(encoding="utf-8").strip()
        if not prompt or prompt.startswith("/"):
            raise ValueError("Use a nonempty review prompt without a leading slash command.")
        return review(args.source.resolve(strict=True), args.source_probe.resolve(strict=True),
                      args.snapshot.resolve(strict=True), prompt)
    except subprocess.TimeoutExpired:
        print("Hydrogen Review: A command did not finish within the time limit.", file=sys.stderr)
        return 1
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Hydrogen Review: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
