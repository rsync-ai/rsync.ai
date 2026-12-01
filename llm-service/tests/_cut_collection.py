"""Skip a suite whose subject the public cut removes.

Not a test module (the name is deliberately not ``test_*``), and not imported by
anything that ships -- only by test modules that call ``skip_if_cut``.

THE PROBLEM. ``scripts/flip/excludes.txt`` deletes private-only files from the
public tree -- the capabilities archive, internal docs, flip tooling. A guard that
reads one of them at import time does not FAIL on the public repo, it raises
``FileNotFoundError`` during collection, and one collection error aborts the whole
pytest session with exit 2: every other suite in the run is lost with it.

WHY A MODULE-LEVEL SKIP AND NOT ``conftest.py``. ``collect_ignore`` and
``pytest_ignore_collect`` govern only paths pytest DISCOVERS for itself. A module
named on the command line is collected unconditionally -- measured on pytest 9.1.1
(2026-09-04):

    bare discovery, hook returns True  ->  1 passed     (the bad module ignored)
    same tree, module named as an arg  ->  Interrupted: 1 error during collection

``ci.yml`` passes directories, but ``doc-links.yml`` names every doc guard as a
FILE, so conftest would cover none of those. A module-level ``pytest.skip`` is
evaluated when the module is imported, whichever way it got there.

WHY IT CANNOT SKIP SOMETHING IT SHOULDN'T. It is keyed on the SUBJECT file -- never
on an env var, ``$CI``, or the repository name -- so in the private repo, where the
subject exists, nothing is skipped and a rename or an accidental deletion still goes
red. The skip names its caller and the missing paths, so it is never silent.

Until v0.3.0 this file also detected suites that imported the AI connector
generator, which the cut used to strip from ``src/agents/tool_generator``. The
generator ships publicly now, so those suites run on both sides of the cut and
that half of the file is gone.
"""

import os
import sys

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_LLM_SERVICE = os.path.dirname(_TESTS_DIR)
_REPO = os.path.dirname(_LLM_SERVICE)


def skip_if_cut(*rel_paths):
    """Skip this whole module when a subject of its is absent from the tree.

    Call at module level, BEFORE the first read of the subject -- the failures this
    exists to prevent are ``FileNotFoundError`` during import, not failed
    assertions, and a collection error takes every other suite in the run with it.

    Paths are repo-relative. Any one of them missing skips the module: a guard that
    cross-references two documents has nothing to say when either is gone.
    """
    import pytest

    missing = [p for p in rel_paths if not os.path.exists(os.path.join(_REPO, p))]
    if missing:
        # Name the caller. pytest reports a module-level skip at the line that RAISED
        # it, which is the line below -- so without this every such skip in the CI log
        # reads "_cut_collection.py:NNN" and the reader cannot tell which guard stood
        # down, or whether the same one stood down three times.
        caller = os.path.basename(sys._getframe(1).f_globals.get("__file__", "?"))
        pytest.skip(
            f"{caller}: subject absent from this tree, removed by the public cut "
            "(scripts/flip/excludes.txt): " + ", ".join(missing),
            allow_module_level=True,
        )
