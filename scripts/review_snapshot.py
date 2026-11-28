"""Prepare approved UTF-8 review text and resolve citations locally."""

import argparse
import ast
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tempfile

from review_macos import checkout_paths, snapshot_inputs


def relative_path(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a repository-relative path.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("Expected a repository-relative path.")
    return value


def patch_path(header, prefix):
    # Git uses C-quoted UTF-8 bytes for tabs, quotes and some non-ASCII names.
    name = header.split("\t", 1)[0]
    if name.startswith('"'):
        try:
            name = ast.literal_eval(name.encode("utf-8").decode("latin1")).encode("latin1").decode("utf-8")
        except (SyntaxError, ValueError, AttributeError) as error:
            raise ValueError("Invalid quoted path in diff header.") from error
    if name == "/dev/null":
        return None
    if not name.startswith(prefix):
        raise ValueError("Use a unified Git diff with a/ and b/ path prefixes.")
    return relative_path(name[len(prefix):])


def diff_spans(lines, base, target):
    """Map contiguous patch lines to a source path, version and starting line."""
    spans = []
    old_path = new_path = None
    old_left = new_left = 0
    old_line = new_line = 0
    for number, line in enumerate(lines, 1):
        if line == r"\ No newline at end of file":
            continue
        if old_left or new_left:
            # diff.suppressBlankEmpty omits the space on an empty context line.
            mark = line[:1] or " "
            if mark not in ("+", "-", " "):
                raise ValueError("Incomplete unified diff hunk.")
            path, version, source_line = (old_path, base, old_line) if mark == "-" else (new_path, target, new_line)
            if path is None or source_line < 1:
                raise ValueError("Diff line has no source location.")
            if mark != "+":
                old_line += 1
                old_left -= 1
            if mark != "-":
                new_line += 1
                new_left -= 1
            if min(old_left, new_left) < 0:
                raise ValueError("Diff line exceeds its hunk range.")
            if (spans and spans[-1]["last"] == number - 1 and spans[-1]["path"] == path
                    and spans[-1]["version"] == version
                    and source_line == spans[-1]["line"] + number - spans[-1]["first"]):
                spans[-1]["last"] = number
            else:
                spans.append(dict(first=number, last=number, path=path, version=version, line=source_line))
        elif line.startswith("diff "):
            old_path = new_path = None
        elif line.startswith("--- "):
            old_path = patch_path(line[4:], "a/")
            new_path = None
        elif line.startswith("+++ "):
            new_path = patch_path(line[4:], "b/")
        elif line.startswith("@@"):
            hunk = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", line)
            if not hunk:
                raise ValueError("Expected an ordinary unified diff hunk.")
            old_line, old_left, new_line, new_left = (int(n) for n in hunk.groups(default="1"))
    if old_left or new_left:
        raise ValueError("Incomplete unified diff hunk.")
    return spans


def entry_map(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
        raise ValueError("Each input needs its exact selected text.")
    version = entry.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("Each input needs a version.")
    text = entry["text"]
    # Git counts LF-delimited lines. A bare CR is part of the selected text.
    normalized = text.replace("\r\n", "\n")
    lines = normalized.split("\n") if normalized else []
    if normalized.endswith("\n"):
        lines.pop()
    if "base_version" in entry:
        base = entry["base_version"]
        if set(entry) != {"text", "base_version", "version"} or not isinstance(base, str) or not base.strip():
            raise ValueError("A diff needs text, base_version and version.")
        return dict(base_version=base, version=version, spans=diff_spans(lines, base, version))
    if set(entry) - {"text", "path", "version", "start_line"}:
        raise ValueError("Unknown source input field.")
    path = relative_path(entry.get("path"))
    start = entry.get("start_line", 1)
    if type(start) is not int or start < 1:
        raise ValueError("start_line must be a positive integer.")
    return dict(path=path, version=version, start_line=start, lines=len(lines))


def write_private(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)


def prepare(entries, source):
    if not isinstance(entries, list) or not entries:
        raise ValueError("Supply a nonempty JSON list of approved inputs on stdin.")
    protected, _ = checkout_paths(source.resolve(strict=True))
    parent = Path("/private/tmp").resolve()
    if any(parent.is_relative_to(path) for path in protected) or any(
        os.path.lexists(path / ".git") for path in (parent, *parent.parents)
    ):
        raise ValueError("Temporary directory must be outside the checkout and Git directories.")
    root = Path(tempfile.mkdtemp(prefix="hydrogen-review.", dir=parent))
    try:
        snapshot = root / "inputs"
        snapshot.mkdir(mode=0o700)
        mapping = {}
        for index, entry in enumerate(entries, 1):
            name = f"review-{index:04d}.txt"
            mapping[name] = entry_map(entry)
            write_private(snapshot / name, entry["text"].encode("utf-8"))
        if {item.name for item in snapshot_inputs(snapshot, protected)} != set(mapping):
            raise ValueError("Snapshot contents differ from the selection.")
        write_private(root / "line-map.json", json.dumps(mapping).encode("utf-8"))
        return root
    except BaseException:
        shutil.rmtree(root)
        raise


def locate(root, name, number, end=None):
    mapping = json.loads((root / "line-map.json").read_bytes())
    entry = mapping.get(name, {})
    spans = entry.get("spans", [])
    if "path" in entry:
        spans = [dict(first=1, last=entry["lines"], path=entry["path"],
                      version=entry["version"], line=entry["start_line"])]
    last = number if end is None else end
    for span in spans:
        if span["first"] <= number <= last <= span["last"]:
            line = span["line"] + number - span["first"]
            location = dict(path=span["path"], version=span["version"], line=line)
            if end is not None:
                location["end_line"] = line + last - number
            return location
    raise ValueError("Citation has no contiguous source location. Check the line or split the range.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_args = commands.add_parser("prepare", help="Read approved inputs from stdin and print the private directory.")
    prepare_args.add_argument("--source", type=Path, default=Path.cwd())
    lookup = commands.add_parser("locate", help="Translate a snapshot line to the selected source version.")
    lookup.add_argument("directory", type=Path)
    lookup.add_argument("name")
    lookup.add_argument("line", type=int)
    lookup.add_argument("end_line", type=int, nargs="?")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            print(prepare(json.load(sys.stdin.buffer), args.source))
        else:
            print(json.dumps(locate(args.directory, args.name, args.line, args.end_line)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Hydrogen Review: {error}\n")


if __name__ == "__main__":
    main()
