"""Has the public-flip cut already run on this checkout?

Not a test module (the name is deliberately not ``test_*``), and not imported by
anything that ships -- only by the flip guards beside it.

WHAT BROKE. Two guards under ``llm-service/tests/`` read the flip's own inputs --
``scripts/flip/excludes.txt`` and ``scripts/flip/delink-docs.sh`` -- to check that
every doc link and every compose entrypoint survives the cut. Those inputs are
themselves cut: ``excludes.txt:132`` is the single line ``scripts/flip``. The
guards' own directory is NOT cut, and deliberately so -- the header of
``excludes.txt`` explains that deleting a test to make the flip quieter is
forbidden.

So both guards ship to the public repo with their subject deleted underneath them.
Run there, they do not skip and they do not pass: every assertion hits a missing
file and the module fails. Six failures on the public repo's first CI run, in the
two files whose entire purpose is proving the cut was clean. That is the same
defect the guards were written to catch, aimed at the guards.

WHY NOT "skip if the file is missing". Because that is a guard that disarms itself.
Rename ``excludes.txt`` in THIS repo and the checks would quietly stop running, with
a green tick and no subject -- the vacuous pass this suite exists to prevent.

THE DISCRIMINATOR. A cut tree is not a broken tree, and the difference is visible:
the cut removes several unrelated things at once. Two witnesses, from two separate
``excludes.txt`` lines: ``scripts/flip`` (which takes ``excludes.txt`` itself) and
``CAPABILITIES-ARCHIVE.md``. Both gone means the cut ran and there is nothing left
to check. Both present means this is the private repo and the guards must run. One
of each is a repo in a state no procedure produces -- a rename, a bad merge, a
partial delete -- and that fails loudly rather than skipping, which is the whole
point.

Until v0.3.0 the second witness was the AI-generator half of
``src/agents/tool_generator/``, which ``llm-service/oss-strip-list.txt`` used to
strip. The generator ships publicly now, so it is present on both sides of the cut
and cannot tell them apart; the witness moved to a file the cut still deletes.
"""

import os

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Two witnesses from separate excludes.txt lines; see the docstring.
_FROM_EXCLUDES = os.path.join("scripts", "flip", "excludes.txt")
_SECOND_WITNESS = "CAPABILITIES-ARCHIVE.md"


def _present(rel):
    return os.path.exists(os.path.join(REPO_ROOT, rel))


def is_a_pre_cut_tree():
    """True in the private repo, False in the public one; fail loudly on a half-cut tree.

    The predicate behind ``require_a_pre_cut_tree`` below, split out because not
    every caller wants a skip. Some need the plain fact of which tree they are in
    -- the release tags now live in only one of the two, and a guard that reads
    them has to know which -- and calling a skipping helper to learn that would
    end the test at the moment it acquired the information.
    """
    import pytest

    excludes, archive = _present(_FROM_EXCLUDES), _present(_SECOND_WITNESS)
    if excludes and archive:
        return True
    if not excludes and not archive:
        return False
    pytest.fail(
        "half-cut tree: %s is %s but %s is %s. No step of the flip produces this -- "
        "the runbook removes both, and the private repo has both. Something was "
        "renamed, half-deleted, or merged wrong, and skipping here would hide it."
        % (_FROM_EXCLUDES, "present" if excludes else "gone",
           _SECOND_WITNESS, "present" if archive else "gone"))


def require_a_pre_cut_tree():
    """Skip on a cut tree, fail on a half-cut one, return on the private repo."""
    import pytest

    if is_a_pre_cut_tree():
        return
    pytest.skip(
        "the public cut has already run on this checkout (%s and %s are both "
        "gone) -- these guards check that the cut WILL be clean, so there is "
        "nothing left for them to read" % (_FROM_EXCLUDES, _SECOND_WITNESS))
