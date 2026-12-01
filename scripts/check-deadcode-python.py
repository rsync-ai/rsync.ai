#!/usr/bin/env python3
"""No llm-service code may be unreachable from an entrypoint unless
scripts/deadcode-python-allowlist.txt names it with a reason.

The Python twin of scripts/check-deadcode.sh; its header says why unreachable
code is not free here. The first Python sweep deleted 9 modules, and 122
functions and 12 classes from the files that stayed, and several misled rather
than merely sat there: a CDC table selector and size estimator no entrypoint
imported; a protocol detector advertising a live GraphQL probe nothing called
and a 0.7 "confident" threshold nothing read (the discoverer records at 0.5,
after re-assembling ``detect_protocol`` by hand); and two ``save_to_directory``
writers a manifest test still named as the write its guard protected.

How it works -- two passes, because Python has no type-checked call graph:

- Module reach. Every module under llm-service/src (tests excluded) is a node.
  An edge is an import anywhere in the file (relative, absolute, or one of the
  bare forms the tool generator uses once its own directory is on sys.path), a
  string constant naming a ``src.*`` module (``importlib``), or the parent
  package a submodule import runs. Where a bare import could mean two modules,
  both count as reached, so the pass can hide a dead module but never invent
  one. A module no entrypoint reaches is reported whole.
- Name reach. vulture, pinned, over the reached modules and the root scripts
  only -- no tests, no unreachable modules. A function only a test calls is dead
  in production, which is exactly what this reports; the same rule as the Go
  check's run without -test. Only code kinds count: class, function, method,
  property, import, and unreachable code. Variables and attributes are vulture's
  noisiest kinds (pydantic and dataclass fields) and are left out.
- Blind spot: vulture matches by NAME across everything it reads, so a dead
  method that shares its name with a live function is never reported. The
  first sweep found several that way, by hand: ConnectorArtifacts'
  ``_write_latest_json`` and ``_download_logo_safe`` hid behind
  session_fast_path's live functions of the same names.
- Entries match on path + name, never line number, so moving code does not
  churn the allowlist.
- The comparison runs both ways. A new finding fails, and so does an allowlist
  line that no longer matches one. That second direction is the control: the
  allowlisted entries are known findings, so a run that silently found nothing
  (vulture's output format changed, an exclude matched everything, the module
  walk found no files) fails as that many stale lines instead of passing.

Exit 0 = clean · 1 = a finding (each printed as a FAIL line) · 2 = setup error
(vulture did not install, did not run, or an entrypoint does not exist).
"""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

VULTURE = "vulture==2.16"
ALLOWLIST = "scripts/deadcode-python-allowlist.txt"
SERVICE = Path("llm-service")
SRC = SERVICE / "src"

# What actually runs. The four `python -m` commands the images, compose files
# and Helm chart start, the offline scaffolder Dockerfile.community ships, and
# the scripts that import llm-service code from outside it. A new entrypoint
# missing from here does not pass silently: everything only it imports is
# reported unreachable.
ROOT_MODULES = (
    "src.gateway.main",
    "src.lifecycle.main",
    "src.agents.tool_generator.service",
    "src.agents.planner.service",
    "src.agents.tool_generator.scaffold.cli",
)
ROOT_FILES = (
    "llm-service/generate_connectors.py",
    "scripts/generate_connector_reference.py",
    "scripts/mcp-connectors/generate_and_smoke.py",
)

# Bare imports resolve against these too: the tool generator and its scripts
# put src/, src/agents/ and src/agents/tool_generator/ (and its agents/) on
# sys.path and import `utils.x`, `agents.y`, `harness.z`.
BARE_PREFIXES = ("src.", "src.agents.", "src.agents.tool_generator.",
                 "src.agents.tool_generator.agents.")

# vulture never sees these decorators' functions called -- the framework calls them.
IGNORE_DECORATORS = ("@app.*,@self.app.*,@router.*,@*_router.*,"
                     "@field_validator,@model_validator,@register_migration")

CODE_KIND = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+): unused (?P<kind>class|function|import|method|property) "
    r"'(?P<name>[^']+)'")
UNREACHABLE = re.compile(r"^(?P<path>.+?):(?P<line>\d+): (?P<msg>unreachable code.*?) \(\d+% confidence")


def setup_error(msg: str) -> None:
    print(f"setup error: {msg}", file=sys.stderr)
    sys.exit(2)


def is_test_path(p: Path) -> bool:
    return ("tests" in p.parts or p.name.startswith("test_")
            or p.name.endswith("_test.py") or p.name == "conftest.py")


def module_name(path: Path) -> str:
    rel = path.relative_to(SERVICE).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def walk_modules() -> dict[str, Path]:
    mods = {}
    for path in sorted(SRC.rglob("*.py")):
        if "__pycache__" in path.parts or is_test_path(path.relative_to(SRC)):
            continue
        mods[module_name(path)] = path
    return mods


def import_edges(tree: ast.AST, current: str, is_pkg: bool, mods: dict[str, Path]) -> set[str]:
    def resolve(base: str, names: list[str]) -> set[str]:
        out = set()
        cands = [base] + [f"{base}.{n}" for n in names]
        cands += [p + c for c in list(cands) for p in BARE_PREFIXES]
        for cand in cands:
            parts = cand.split(".")
            for i in range(len(parts), 0, -1):
                m = ".".join(parts[:i])
                if m in mods:
                    out.add(m)
                    break
        return out

    deps: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                deps |= resolve(alias.name, [])
        elif isinstance(node, ast.ImportFrom):
            names = [a.name for a in node.names]
            if node.level:
                pkg = current.split(".") if is_pkg else current.split(".")[:-1]
                pkg = pkg[: len(pkg) - (node.level - 1)]
                base = ".".join(pkg + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            deps |= resolve(base, names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in mods:
            deps.add(node.value)
    return deps


def reach(mods: dict[str, Path]) -> set[str]:
    edges = {}
    for name, path in mods.items():
        tree = ast.parse(path.read_text(), filename=str(path))
        deps = import_edges(tree, name, path.name == "__init__.py", mods)
        parts = name.split(".")
        deps |= {".".join(parts[:i]) for i in range(1, len(parts)) if ".".join(parts[:i]) in mods}
        edges[name] = deps
    stack = list(ROOT_MODULES)
    for f in ROOT_FILES:
        stack += import_edges(ast.parse(Path(f).read_text(), filename=f), "", False, mods)
    seen: set[str] = set()
    while stack:
        m = stack.pop()
        if m not in seen and m in mods:
            seen.add(m)
            stack.extend(edges[m])
    return seen


def run_vulture(files: list[str]) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        pip = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
             "--no-compile", "--target", tmp, VULTURE],
            capture_output=True, text=True)
        if pip.returncode != 0:
            setup_error(f"pip install {VULTURE} failed:\n{pip.stderr}")
        env = dict(os.environ, PYTHONPATH=tmp)
        res = subprocess.run(
            [sys.executable, "-m", "vulture", "--min-confidence", "60",
             "--ignore-decorators", IGNORE_DECORATORS, *files],
            capture_output=True, text=True, env=env)
    # vulture: 0 = nothing found, 3 = dead code found; anything else did not run.
    if res.returncode not in (0, 3):
        setup_error(f"vulture exited {res.returncode}:\n{res.stderr}{res.stdout}")
    return res.stdout.splitlines()


def main() -> int:
    os.chdir(Path(__file__).resolve().parent.parent)
    mods = walk_modules()
    missing = [r for r in ROOT_MODULES if r not in mods] + [f for f in ROOT_FILES if not Path(f).is_file()]
    if missing:
        setup_error(f"entrypoint not found (renamed? update ROOT_MODULES/ROOT_FILES): {missing}")

    reached = reach(mods)
    found: dict[str, str] = {}  # allowlist key -> where, for the FAIL line
    unreachable_code: list[str] = []
    for name in sorted(set(mods) - reached):
        found[str(mods[name])] = "no entrypoint imports this module"

    files = sorted(str(mods[m]) for m in reached) + list(ROOT_FILES)
    for line in run_vulture(files):
        if m := CODE_KIND.match(line):
            found.setdefault(f"{m['path']} {m['name']}", f"unused {m['kind']}, line {m['line']}")
        elif m := UNREACHABLE.match(line):
            unreachable_code.append(f"{m['path']}:{m['line']}: {m['msg']}")

    allowed = set()
    for raw in Path(ALLOWLIST).read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            allowed.add(" ".join(line.split()))

    print(f"{VULTURE} over {len(files)} files; {len(reached)} of {len(mods)} modules reached "
          f"from {len(ROOT_MODULES)} entrypoints + {len(ROOT_FILES)} scripts")
    fails = []
    for key in sorted(set(found) - allowed):
        fails.append(f"unreachable and not allowlisted: {key} ({found[key]})")
    for key in sorted(allowed - set(found)):
        fails.append(f"allowlisted but no longer unreachable -- delete the line from {ALLOWLIST}: {key}")
    for where in unreachable_code:
        fails.append(f"code that can never run (delete it; not allowlistable): {where}")
    for f in fails:
        print(f"  FAIL  {f}")
    if fails:
        print(f"""
Code nothing an entrypoint runs can reach. In order of preference:
  1. delete it (and its test, if only the test called it);
  2. if only tests need it, move it under tests/;
  3. if it is kept on purpose, add "<path>" (a whole module) or "<path> <name>"
     to {ALLOWLIST} under a comment saying why and what would retire it.
A stale allowlist line just needs deleting.""")
        return 1
    print(f"  ok    {len(found)} unreachable, all {len(allowed)} allowlisted; nothing else unreachable")
    return 0


if __name__ == "__main__":
    sys.exit(main())
