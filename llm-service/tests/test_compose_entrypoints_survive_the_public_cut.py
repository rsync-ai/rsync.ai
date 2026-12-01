"""A shipped compose file or the chart may not command a Python module the public cut deletes.

WHAT BROKE. `docker-compose.yml` ran

    command: ["python", "-m", "src.agents.tool_generator.service"]

while the cut deleted `src/agents/tool_generator/service.py` (it was on the
generator strip list, `llm-service/oss-strip-list.txt`). `docker-compose.yml` is
not on `scripts/flip/excludes.txt`, so the public repo shipped that line verbatim.
The container started, imported nothing, and died: `No module named
src.agents.tool_generator.service`. `docs/deployment/self-hosting.md` hands a VM
self-hoster `-f docker-compose.yml -f docker-compose.prod.yml`, and the prod overlay
adds `restart: unless-stopped`, so one dead container became a crash loop on a
supported public path. The fix then was a de-linker rewrite of that command.

v0.3.0 ships the generator, so the strip list, and the rewrite, are gone: the
module survives the cut and the command is right as written. The rule this file
holds did not change -- every `python -m` a shipped compose file or the chart
commands names a module the public tree keeps. `scripts/flip/excludes.txt` is now
the only thing that can break it.

WHY A STATIC GUARD. Executing the cut means `git rm -r` + `rm -rf` over hundreds of
paths; a unit test in a working checkout may not do that. What it can hold is the
invariant: the module's file exists here, and no excludes.txt entry covers it.

WHY IT CANNOT PASS VACUOUSLY. The compose sweep must find a plausible number of
entrypoints (seven today) and the chart regex at least one. The controls pin the
removal check from both ends: a compose file excludes.txt names must read as
removed, and the two generation entrypoints -- `src.lifecycle.main` (the chart)
and `src.agents.tool_generator.service` (compose, since v0.3.0) -- must read as
kept. If excludes.txt is renamed or the command syntax changes, these fail instead
of ranging over nothing.
"""

import os
import re

import pytest

import _flip_cut

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

EXCLUDES_LIST = os.path.join("scripts", "flip", "excludes.txt")
CHART = os.path.join("deploy", "helm", "rsync-ai", "templates", "apps", "generation.yaml")
RUNBOOK = os.path.join("docs", "internal", "public-flip-runbook.md")

# The chart's tool-generator entrypoint (spec upload only; see generation.yaml).
LIFECYCLE = "src.lifecycle.main"
# The AI connector generator, which compose commands and the cut keeps since v0.3.0.
GENERATOR = "src.agents.tool_generator.service"
# A compose file excludes.txt removes: the control that the removal check can say yes.
EXCLUDED_COMPOSE = "docker-compose.observability.yml"

# `command: ["python", "-m", "<module>"]`, the only entrypoint form the root compose
# files use. Seven sites today across three files; the floor is set under that so an
# ordinary edit does not move it, while a broken regex still fails loudly.
COMMAND = re.compile(r'command:\s*\[\s*"python"\s*,\s*"-m"\s*,\s*"([A-Za-z0-9_.]+)"\s*\]')
MIN_COMMANDS = 5
# The chart builds its command through a Helm `list`, not a JSON array.
CHART_COMMAND = re.compile(r'"command"\s*\(list\s*"python"\s*"-m"\s*"([A-Za-z0-9_.]+)"\)')


@pytest.fixture(autouse=True)
def _only_before_the_cut():
    """These guards read files the cut deletes; see _flip_cut for why not a skipif."""
    _flip_cut.require_a_pre_cut_tree()


def _read(rel):
    path = os.path.join(REPO_ROOT, rel)
    if not os.path.isfile(path):
        pytest.fail("%s is missing -- this guard's subject moved or was renamed" % rel)
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _removed():
    """Every repo-relative path the public cut takes away."""
    out = []
    for line in _read(EXCLUDES_LIST).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line.rstrip("/"))
    if not out:
        pytest.fail("%s parsed to zero paths" % EXCLUDES_LIST)
    return out


def _is_removed(path, removed):
    return any(path == r or path.startswith(r + "/") for r in removed)


def _module_path(module):
    """Where a `python -m` module under llm-service/ lives, or None if nowhere."""
    base = os.path.join("llm-service", *module.split("."))
    for candidate in (base + ".py", os.path.join(base, "__main__.py"),
                      os.path.join(base, "__init__.py")):
        if os.path.isfile(os.path.join(REPO_ROOT, candidate)):
            return candidate
    return None


def _compose_files():
    root = [n for n in sorted(os.listdir(REPO_ROOT))
            if n.startswith("docker-compose") and n.endswith(".yml")]
    if not root:
        pytest.fail("no docker-compose*.yml at the repo root -- the sweep has no subject")
    return root


def _entrypoints():
    """(file, module) for every `python -m` command in a compose file the cut keeps."""
    removed = _removed()
    found = []
    for name in _compose_files():
        if _is_removed(name, removed):
            continue                      # this compose file is not shipped
        for module in COMMAND.findall(_read(name)):
            found.append((name, module))
    return found


# --------------------------------------------------------------------------- floors


def test_the_command_sweep_actually_finds_entrypoints():
    """A count of zero is not a pass; it is the regex being broken."""
    found = _entrypoints()
    assert len(found) >= MIN_COMMANDS, (
        "found only %d `python -m` command(s) across the shipped compose files "
        "(expected at least %d) -- the COMMAND regex no longer matches the file's "
        "syntax, so the assertion below is vacuous. Found: %r"
        % (len(found), MIN_COMMANDS, found)
    )


def test_the_removal_check_can_say_both_yes_and_no():
    """Control: one path the cut removes reads as removed, the two entrypoints as kept.

    Without the first half, an excludes.txt that stopped parsing would let every
    entrypoint pass as a survivor and the guard would confirm nothing.
    """
    removed = _removed()
    assert os.path.isfile(os.path.join(REPO_ROOT, EXCLUDED_COMPOSE)), (
        "%s is gone -- pick another compose file excludes.txt names" % EXCLUDED_COMPOSE)
    assert _is_removed(EXCLUDED_COMPOSE, removed), (
        "%s no longer reads as removed by the cut -- either excludes.txt stopped "
        "naming it (pick another control) or the removal check is broken"
        % EXCLUDED_COMPOSE)

    for module in (LIFECYCLE, GENERATOR):
        path = _module_path(module)
        assert path is not None, "%s has no file -- update this control" % module
        assert not _is_removed(path, removed), (
            "%s (%s) is now removed by the cut, and a shipped entrypoint commands it"
            % (module, path))


# --------------------------------------------------------------------------- the rule


def test_every_shipped_compose_entrypoint_survives_the_cut():
    """The invariant: nothing a shipped compose file commands may vanish with the cut."""
    removed = _removed()
    offenders = []
    for name, module in _entrypoints():
        path = _module_path(module)
        if path is None:
            offenders.append("%s commands `python -m %s`, which resolves to no file "
                             "under llm-service/" % (name, module))
        elif _is_removed(path, removed):
            offenders.append("%s commands `python -m %s` (%s), which "
                             "scripts/flip/excludes.txt removes" % (name, module, path))
    assert not offenders, (
        "A shipped compose file commands a module the public tree will not have:\n  "
        + "\n  ".join(offenders)
    )


def test_the_chart_entrypoints_survive_the_cut():
    """Same rule for the chart, whose command is a Helm `list`, not a JSON array."""
    chart = _read(CHART)
    commanded = CHART_COMMAND.findall(chart)
    assert commanded, (
        "%s no longer builds a `\"command\" (list \"python\" \"-m\" ...)` -- this "
        "assertion has nothing to check and would pass on any file." % CHART
    )
    removed = _removed()
    for module in commanded:
        path = _module_path(module)
        assert path is not None and not _is_removed(path, removed), (
            "%s commands `python -m %s`, which the public tree will not have "
            "(file: %r)" % (CHART, module, path))


def test_the_runbook_stages_what_the_markdown_pathspec_cannot():
    """The de-linker's repairs have to reach the commit, not just the disk.

    Section 2c stages the de-linker's output with `git add -u -- '*.md'`, and
    docker-compose.yml -- a PATCHED file whose doc-pointer comments the de-linker
    rewrites -- was already staged, unrepaired, by step 2's `git add -A`. Without a
    second staging step the rewrite happens, nothing goes red, and the published
    commit still carries the unrepaired file.
    """
    runbook = _read(RUNBOOK)
    assert "git add -u -- '*.md'" in runbook, (
        "%s no longer stages the de-linker's markdown output the way this guard "
        "expects -- re-read 2c before trusting the assertion below." % RUNBOOK
    )
    assert "git diff --name-only -z | xargs -0 -r git add --" in runbook, (
        "%s stages only '*.md' after running the de-linker. Its PATCHED files "
        "(docker-compose.yml today) would be repaired on disk and committed unrepaired."
        % RUNBOOK
    )
