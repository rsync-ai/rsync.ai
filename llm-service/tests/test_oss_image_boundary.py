"""Both llm-service images are built from the public tree, and nothing tracked goes missing.

Two images, two shapes:

  * `Dockerfile.community` -- the published `llm-service-oss` image the quickstart runs
    as llm-service, planner and (since v0.3.0) the AI connector generator. It COPYs
    the whole `src/` and `prompts/` trees, the way the private `Dockerfile` does.
  * `Dockerfile.oss` -- the published `connector-lifecycle` image the Helm chart runs
    as `tool-generator`. An ALLOWLIST over the same trees, against the slimmer
    `requirements-oss.txt`. It may ship less than the community image, never more.

An allowlist COPY is silent when a NEW module appears: nothing errors, the module is
just missing at runtime. `test_every_tracked_source_file_ships_in_the_community_image`
walks `git ls-files` and requires every tracked file under `src/` and `prompts/` to
reach the community image, so going back to an allowlist there cannot quietly drop
one. Whether the slim image's allowlist CLOSES is
`test_lifecycle_image_can_scaffold.py`'s question.

`git ls-files`, not a filesystem walk: `__pycache__` and locally generated artifacts are
untracked by design and are not part of the build context question.

Until v0.3.0 this file enforced `llm-service/oss-strip-list.txt`, the list of paths the
public cut and both images withheld. The AI generator ships publicly now, so that list
and its partition are gone.
"""

import os
import re
import subprocess

import pytest

LLM_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
REPO_ROOT = os.path.normpath(os.path.join(LLM_DIR, ".."))
DOCKERFILE_COMMUNITY = os.path.join(LLM_DIR, "Dockerfile.community")
DOCKERFILE_LIFECYCLE = os.path.join(LLM_DIR, "Dockerfile.oss")
FLIP_RUNBOOK = os.path.join(REPO_ROOT, "docs", "internal", "public-flip-runbook.md")

# Only these two trees are checked. Everything else in the build context
# (requirements*.txt, the Dockerfiles themselves) is copied explicitly or irrelevant.
PARTITIONED_TREES = ("src", "prompts")


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _copy_sources(dockerfile_path):
    """Source paths named by COPY lines, relative to the build context."""
    srcs = []
    for line in _read(dockerfile_path).splitlines():
        m = re.match(r"^\s*COPY\s+(?!--)(\S+)\s+(\S+)\s*$", line)
        if not m:
            continue
        srcs.append(m.group(1).rstrip("/"))
    return srcs


def _tracked(tree):
    out = subprocess.run(
        ["git", "ls-files", tree],
        cwd=LLM_DIR, capture_output=True, text=True, check=True,
    ).stdout.split()
    return [p for p in out if p]


def _under(path, prefix):
    return path == prefix or path.startswith(prefix + "/")


# --------------------------------------------------------------------------- #
# Vacuity guard: every assertion below is trivially true against empty inputs.
# --------------------------------------------------------------------------- #

def test_inputs_are_non_empty():
    """A parser that silently stops matching turns this whole file green."""
    community = [c for c in _copy_sources(DOCKERFILE_COMMUNITY) if c.split("/")[0] in PARTITIONED_TREES]
    assert set(community) >= {"src", "prompts"}, f"Dockerfile.community COPY parse: {community}"

    lifecycle = _copy_sources(DOCKERFILE_LIFECYCLE)
    assert len(lifecycle) >= 10, f"Dockerfile.oss COPY parse: {lifecycle}"

    # ~280 tracked files under src/ + prompts/. The floor only has to separate "the
    # corpus shrank" from "git ls-files returned nothing".
    tracked = [p for tree in PARTITIONED_TREES for p in _tracked(tree)]
    assert len(tracked) >= 150, f"git ls-files returned {len(tracked)} files"


def test_every_tracked_source_file_ships_in_the_community_image():
    """No tracked file under src/ or prompts/ may be silently absent from the image."""
    copies = _copy_sources(DOCKERFILE_COMMUNITY)
    missing = [
        path
        for tree in PARTITIONED_TREES
        for path in _tracked(tree)
        if not any(_under(path, c) for c in copies)
    ]
    assert not missing, (
        "these tracked files reach no COPY line in Dockerfile.community, so they are "
        f"missing from the image the quickstart runs: {sorted(missing)[:20]}"
    )


def test_lifecycle_image_ships_a_subset_of_tracked_files():
    """Every Dockerfile.oss COPY names a tracked path the community image also ships."""
    community = _copy_sources(DOCKERFILE_COMMUNITY)
    tracked = [p for tree in PARTITIONED_TREES for p in _tracked(tree)]
    bad = []
    for src in _copy_sources(DOCKERFILE_LIFECYCLE):
        if src.split("/")[0] not in PARTITIONED_TREES:
            continue
        if not any(_under(t, src) for t in tracked):
            bad.append(f"{src}: no tracked file at or under it (renamed? the build breaks)")
        elif not any(_under(src, c) for c in community):
            bad.append(f"{src}: COPY'd by Dockerfile.oss but not by Dockerfile.community")
    assert not bad, "Dockerfile.oss allowlist drifted:\n  " + "\n  ".join(bad)


def test_flip_runbook_never_deletes_what_the_images_copy():
    """The flip runbook's deletions must leave every image buildable from the public tree.

    The runbook is the record of the one-time 2026-09 flip; later releases cut with
    `scripts/flip/materialise-cut.sh`. Its shell blocks are still copy-pasteable, so
    a deletion that would break the community image, or a recursive `rm` nothing
    literal bounds, stays red here.

    Skipped once the flip has run, since `scripts/flip/excludes.txt` deletes the whole
    `docs/internal` tree the runbook lives in. Keyed on that TREE, not on the file: a
    runbook that was renamed or deleted while its directory still stands is the drift
    this test exists for, and still fails.
    """
    if not os.path.exists(FLIP_RUNBOOK):
        internal = os.path.join(REPO_ROOT, "docs", "internal")
        assert not os.path.isdir(internal), (
            "docs/internal/public-flip-runbook.md is gone but docs/internal/ is still "
            "here, so this is a rename rather than the public cut. Repoint FLIP_RUNBOOK "
            "-- as written this check would silently stop comparing the two path lists."
        )
        pytest.skip("docs/internal was removed by scripts/flip/excludes.txt")
    text = _read(FLIP_RUNBOOK)

    # Nothing the community image needs may appear in the runbook's rm -rf.
    needed = [
        "llm-service/src/gateway",
        "llm-service/src/agents/planner",
        "llm-service/prompts",
        "llm-service/src/agents/tool_generator/deployment",
    ]
    # The verb set is deliberately wider than `rm -rf`: a hard-coded path is just as
    # gone via `rm -r`, `git clean -xfd`, `rmdir` or `find ... -delete`, and keying on
    # two literal strings let all four through.
    rm_lines = [
        ln for ln in text.splitlines()
        if re.search(r"\brm\s+-|\bgit\s+rm\b|\bgit\s+clean\b|\brmdir\b|-delete\b", ln)
    ]
    haystack = "\n".join(rm_lines)
    deleted = [p for p in needed if p in haystack]
    assert not deleted, (
        "public-flip-runbook.md deletes paths the community image COPYs, so the "
        f"public repo could not build llm-service-oss: {deleted}"
    )

    # B9. Everything above can only see a HARD-CODED path. A deletion driven by a shell
    # variable names nothing the substring scan can match, so it removes the same tree
    # while passing silently. The line §2d retired was exactly that -- `rm -rf "${EXCLUDES[@]}"`
    # over a list whose bare `.claude` entry expands, in a developer checkout, to
    # `rm -rf .claude` across every live worktree.
    #
    # Line-anchored at `^\s*rm`, so the commented-out copy §2d keeps -- quoting the retired
    # line in order to explain its own fix -- can never match, because `#` is not whitespace.
    # Fires only on a RECURSIVE rm whose operand has no literal prefix, so §2a's
    # `rm -rf "llm-service/$rel"` stays legal: it is bounded by a literal, its target is
    # existence-checked on the line above it, and its CONTENT question is already answered
    # by test_every_tracked_source_file_is_either_shipped_or_stripped.
    rm_call = re.compile(r"^\s*rm\s+((?:-[A-Za-z]+\s+)*)(\S+)")

    # Positive denominator: the assertion below is vacuously true if this scanner stops
    # matching. The runbook has 3 rm calls today (§2a:297, §2d:465, §2d:474).
    scanned = [ln for ln in text.splitlines() if rm_call.match(ln)]
    assert len(scanned) >= 3, (
        f"the rm-call scanner matched {len(scanned)} lines in public-flip-runbook.md; it "
        "has stopped parsing and the unanchored-deletion check below is vacuous"
    )

    unanchored = []
    for n, ln in enumerate(text.splitlines(), 1):
        m = rm_call.match(ln)
        if not m:
            continue
        flags = m.group(1).replace("-", "").lower()
        if "r" not in flags:
            continue
        if re.match(r"""^["']?\$""", m.group(2)):
            unanchored.append(f"{n}: {ln.strip()}")
    assert not unanchored, (
        "public-flip-runbook.md runs a recursive `rm` on a bare variable expansion. "
        "Nothing literal bounds what it deletes, and the hard-coded-path check above is "
        "blind to it. Delete a captured manifest path-by-path as §2d does, or give the "
        f"operand a literal prefix: {unanchored}"
    )
