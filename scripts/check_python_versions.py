#!/usr/bin/env python3
"""Check that every Python version reference matches the main Dockerfile.

The ``FROM python:X.Y`` line in ``Dockerfile`` is the source of truth.
Renovate does not update the Python image, so bumps are done by hand;
this check makes sure no file is left behind.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FROM_RE = re.compile(r"^FROM\s+python:(\d+)\.(\d+)", re.MULTILINE | re.IGNORECASE)


def read(path):
    return (ROOT / path).read_text(encoding="utf-8")


def dockerfile_version(path):
    match = FROM_RE.search(read(path))
    return (int(match[1]), int(match[2])) if match else None


def main():
    reference = dockerfile_version("Dockerfile")
    if reference is None:
        print("Dockerfile: no 'FROM python:X.Y' line found")
        return 1
    major, minor = reference
    expected = f"{major}.{minor}"
    errors = []

    for path in ("Dockerfile.production", "mock/Dockerfile"):
        found = dockerfile_version(path)
        if found != reference:
            shown = "none" if found is None else f"{found[0]}.{found[1]}"
            errors.append(f"{path}: python:{shown}, expected python:{expected}")

    black_target = re.search(
        r"^target-version\s*=\s*(.+)$", read("pyproject.toml"), re.M
    )
    wanted = f"['py{major}{minor}']"
    if not black_target or black_target[1].strip() != wanted:
        shown = black_target[1].strip() if black_target else "missing"
        errors.append(
            f"pyproject.toml: black target-version {shown}, expected {wanted}"
        )

    pyupgrade_flags = re.findall(r"--py\d+-plus", read(".pre-commit-config.yaml"))
    wanted_flag = f"--py{major}{minor}-plus"
    if pyupgrade_flags != [wanted_flag]:
        shown = ", ".join(pyupgrade_flags) or "missing"
        errors.append(
            f".pre-commit-config.yaml: pyupgrade {shown}, expected {wanted_flag}"
        )

    if errors:
        print(f"Python version mismatch (Dockerfile uses python:{expected}):")
        for error in errors:
            print(f"  {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
