"""Plan the next release and write its changelog for GitHub Actions."""

import argparse
import json
import re
import subprocess
from pathlib import Path

CONVENTIONAL = re.compile(r"([a-z][a-z0-9-]*)(?:\([^)]+\))?(!)?: (.+)")
BREAKING = re.compile(r"^BREAKING[ -]CHANGE: *(.*(?:\n(?!\s*$|[\w-]+: ).+)*)", re.MULTILINE)


def git(*args):
    return subprocess.check_output(["git", *args], text=True, encoding="utf-8")


def release_plan(previous_tag, initial_version):
    """Return a version and notes, or no notes when HEAD is already released."""
    revision = "HEAD"
    if previous_tag:
        if not re.fullmatch(r"v\d+\.\d+\.\d+", previous_tag):
            raise ValueError(f"Expected a release tag in vMAJOR.MINOR.PATCH form: {previous_tag}")
        previous_ref = f"refs/tags/{previous_tag}"
        if subprocess.run(["git", "merge-base", "--is-ancestor", previous_ref, "HEAD"]).returncode:
            raise ValueError(f"Latest release {previous_tag} is outside this revision's history")
        major, minor, patch = map(int, previous_tag[1:].split("."))
        revision = f"{previous_ref}..HEAD"

    log = git("log", "-z", "--format=%h%x00%P%x00%s%x00%b", revision)
    if not log and previous_tag:
        return previous_tag[1:], ""

    sections = {"Breaking changes": [], "Features": [], "Other changes": []}
    fields = iter(log.removesuffix("\0").split("\0")) if log else iter(())
    for commit, parents, subject, body in zip(fields, fields, fields, fields, strict=True):
        conventional = CONVENTIONAL.fullmatch(subject)
        details = BREAKING.findall(body)
        if details or (conventional and conventional[2]):
            section = "Breaking changes"
        elif conventional and conventional[1] == "feat":
            section = "Features"
        elif len(parents.split()) > 1:
            continue
        else:
            section = "Other changes"
        description = conventional[3] if conventional else subject
        entry = f"- {description} (`{commit}`)"
        for detail in details:
            if detail.strip():
                entry += "\n  " + "\n  ".join(detail.splitlines())
        sections[section].append(entry)

    version = initial_version
    if previous_tag:
        if sections["Breaking changes"]:
            version = f"{major + 1}.0.0"
        elif sections["Features"]:
            version = f"{major}.{minor + 1}.0"
        else:
            version = f"{major}.{minor}.{patch + 1}"

    scope = f"Changes since {previous_tag}." if previous_tag else "Initial release."
    notes = [f"{scope}\n"]
    for heading, entries in sections.items():
        if entries:
            notes.extend([f"## {heading}\n", "\n".join(entries), ""])
    return version, "\n".join(notes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-tag", default="")
    parser.add_argument("--notes-file", type=Path, required=True)
    args = parser.parse_args()
    initial_version = json.loads(Path("package.json").read_text(encoding="utf-8"))["version"]
    try:
        version, notes = release_plan(args.previous_tag, initial_version)
    except ValueError as error:
        parser.error(str(error))
    if notes:
        args.notes_file.write_text(notes, encoding="utf-8")
    print(f"version={version}")
    print(f"publish={'true' if notes else 'false'}")


if __name__ == "__main__":
    main()
