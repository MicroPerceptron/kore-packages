#!/usr/bin/env python3
"""Check the literal workflow references shipped by this registry checkout.

This is deliberately a tracked-file check, not a general Actions YAML linter:
all `uses` references in our workflows and composite actions are literal.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
USES = re.compile(r"^\s*(?:-\s*)?uses:\s*([^#\s]+)\s*(?:#.*)?$")
PINNED = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[^@]+)?@[0-9a-f]{40}")


def faults(root: Path, tracked: set[str]) -> list[str]:
    problems = []
    declarations = sorted(path for path in tracked if
                          path.startswith(".github/") and path.endswith((".yml", ".yaml")))
    for path in declarations:
        for line, text in enumerate((root / path).read_text().splitlines(), 1):
            match = USES.fullmatch(text)
            if not match:
                continue
            ref = match[1]
            where = f"{path}:{line}"
            if ref.startswith("./"):
                target = PurePosixPath(ref[2:])
                if target.is_absolute() or ".." in target.parts:
                    problems.append(f"{where}: invalid local reference {ref}")
                    continue
                candidates = ([str(target)] if target.suffix in (".yml", ".yaml") else
                              [str(target / name) for name in ("action.yml", "action.yaml")])
                if not any(at in tracked and (root / at).is_file() for at in candidates):
                    problems.append(f"{where}: local reference {ref} has no tracked metadata")
            elif not PINNED.fullmatch(ref):
                problems.append(f"{where}: external reference {ref} needs a full commit SHA")
    return problems


def main() -> int:
    names = subprocess.check_output(["git", "ls-files", "-z", "--", ".github"], cwd=ROOT)
    tracked = set(names.decode().split("\0"))
    problems = faults(ROOT, tracked)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("Tracked workflow references: PASS")
    return bool(problems)


if __name__ == "__main__":
    raise SystemExit(main())
