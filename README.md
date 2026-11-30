# Hydrogen Review

**Hydrogen Review was retired on November 30, 2026.** Google’s Antigravity FAQ says consumer plans do not support running `agy -p` inside third-party coding agents such as Codex. If you installed this skill, stop using it with a consumer Antigravity plan. A Gemini API version is on hold. [Google Antigravity FAQ](https://antigravity.google/docs/faq/#can-i-use-antigravity-cli-headless-mode-in-third-party-coding-agents-or-automate-account-switching)

The original setup and usage instructions below are kept for reference.

Hydrogen Review is a Codex skill that asks Gemini 4 Hydrogen High for a second code review through Antigravity CLI (`agy`). Codex checks Gemini's findings against your code before reporting them. A review is read-only.

## Why use Hydrogen Review?

Ask Gemini directly when a short snippet gives it enough context. Use Hydrogen Review before merging a change that spans files, such as a permission check shared by several routes. Codex gathers the diff and relevant code for the version you want reviewed, so you can skip copying files into a chat. It then checks Gemini's findings and points you to the affected lines.

## Before you start

- Have Codex and a signed-in Antigravity CLI on the same Mac. Run `agy models` and check that `gemini-4-hydrogen-high` is listed. [Antigravity CLI authentication](https://antigravity.google/docs/install?tab=cli)
- The bundled launcher requires macOS, `agy` at `~/.local/bin/agy`, and the standard login Keychain. It uses `/usr/bin/python3` (Python 3.9 or later) from Apple's Command Line Tools or a standard installation at `/Applications/Xcode.app`. The skill stops on other platforms. [Platform support](SKILL.md#other-platforms)
- For Git projects, use a normal checkout or worktree. A review stops if Git environment overrides can change which checkout or metadata it sees.

## Install

Use GitHub's **Code** menu to clone the repository or download the source as a ZIP. Open the clone or extracted source folder in your terminal.

Copy the skill and its scripts into your personal Codex skills folder. Use the same commands after updating the source to refresh an existing installation.

```sh
skill_dir="$HOME/.agents/skills/hydrogen-review"
mkdir -p "$skill_dir/agents" "$skill_dir/scripts"
cp SKILL.md "$skill_dir/"
cp agents/openai.yaml "$skill_dir/agents/"
cp scripts/review_macos.py scripts/review_settings.py scripts/review_snapshot.py "$skill_dir/scripts/"
```

If `$hydrogen-review` doesn't appear in the skill picker, restart Codex. [Codex skill discovery](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills)

## Use it

Open the project you want to review in Codex. Invoke `$hydrogen-review` explicitly and name what to review.

```text
Use $hydrogen-review to review my uncommitted changes and verify the findings.
```

You can also name a commit, a branch comparison, a file, or a feature. Codex selects the matching files and Git versions, runs Hydrogen, and checks the findings against that scope.

## What goes to Google

The review prompt and the approved files, diffs, and context are sent to Gemini through Antigravity. Approve only material you can share with Google. A local helper numbers the selected inputs in a private temporary folder and keeps their source paths, versions, and line map in a separate file outside the review workspace. This lets you review a file such as `AGENTS.md` as text without letting Antigravity load it automatically as a rule.

The macOS launcher uses a fresh temporary home for each run. It checks that it can read the snapshot and that it cannot read the original checkout or its Git metadata. The temporary home keeps review output apart from your saved Antigravity conversations and settings. The session policy denies shell commands, web and MCP tools, and file writes by the review agent.

Antigravity gets read-only access to its existing sign-in files. Inside the sandbox, only Apple's signed `/usr/bin/security` can open the login Keychain database directly. [Full review workflow](SKILL.md)

## Run the tests

From the project directory, run the local regression suite on macOS. It uses disposable fixtures and runs without signing in or submitting a Gemini prompt.

```sh
/usr/bin/python3 -B -m unittest discover -s tests -v
```

A signed-in test on macOS also confirmed that the launcher returned the expected review for a synthetic file.

## License

Hydrogen Review is available under the [MIT License](LICENSE).
