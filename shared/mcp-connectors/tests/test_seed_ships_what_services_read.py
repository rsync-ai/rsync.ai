"""Every path a service reads from the connector tree is baked into the seed image.

BUG CLASS: a file a service reads at runtime is absent from the seeded volume.
Cloud bind-mounts ./shared/mcp-connectors, so it sees the whole tree. A self-host
install sees only what Dockerfile.seed's allowlist COPY bakes into the
mcp_connectors volume, and a reader that finds nothing falls back quietly
(auth_inferrer._load_oauth_registry returns {}, the gateway's loadOAuthRegistry
uses a built-in list), so nothing fails: the feature is just missing. That is how
oauth/ went unshipped while the AI connector generator, which resolves and
registers OAuth providers there, was released to self-host in v0.3.0.

The census is derived, not listed: every `/app/shared/mcp-connectors/<top>` literal
and every Go `GetMCPConnectorsPath() + "/<top>"` in non-test code names a
top-level path that some service reads, and each must be a COPY source in
Dockerfile.seed and must not be dropped by the build context's .dockerignore.

WHY IT CANNOT PASS VACUOUSLY. The census has to find the readers it exists to
protect (public/, internal/, base_connector.py), so a broken grep or a moved
tree fails here instead of asserting over nothing.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # shared/mcp-connectors
REPO = ROOT.parents[1]

_READ_PATTERNS = (
    re.compile(r"/app/shared/mcp-connectors/([A-Za-z0-9_.-]+)"),
    re.compile(r'GetMCPConnectorsPath\(\)\s*\+\s*"/([A-Za-z0-9_.-]+)'),
)


def _is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        "/tests/" in f"/{path}"
        or name.endswith("_test.go")
        or name.startswith("test_")
        or name == "conftest.py"
    )


def _reads() -> dict[str, set[str]]:
    files = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py", "*.go"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.split("\0")
    reads: dict[str, set[str]] = {}
    for rel in filter(None, files):
        if _is_test(rel):
            continue
        try:
            text = (REPO / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for pattern in _READ_PATTERNS:
            for top in pattern.findall(text):
                reads.setdefault(top, set()).add(rel)
    return reads


def _baked() -> set[str]:
    dockerfile = (ROOT / "Dockerfile.seed").read_text()
    seed_part = dockerfile.split("WORKDIR /seed", 1)[1]
    return {
        src.rstrip("/")
        for src in re.findall(r"^COPY\s+(?!--)(\S+)\s+\./", seed_part, flags=re.M)
    }


def _ignored_top_level() -> set[str]:
    out = set()
    for line in (ROOT / ".dockerignore").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "*" not in line:
            out.add(line.strip("/"))
    return out


def test_the_census_finds_the_readers_it_protects():
    reads = _reads()
    missing = {"public", "internal", "base_connector.py"} - reads.keys()
    assert not missing, (
        f"the census found no service reading {sorted(missing)}; the walk is broken "
        "and every assertion below would be ranging over nothing"
    )


def test_every_path_a_service_reads_is_baked_into_the_seed():
    baked = _baked()
    assert {"public", "internal", "base_connector.py"} <= baked, sorted(baked)
    unbaked = {top: sorted(by) for top, by in _reads().items() if top not in baked}
    assert not unbaked, (
        "A service reads these paths from the connector tree, but Dockerfile.seed "
        "does not bake them, so a self-host install never has them (cloud bind-mounts "
        f"the whole tree and hides the gap): {unbaked}"
    )


def test_no_path_a_service_reads_is_dropped_from_the_seed_context():
    dropped = sorted(_reads().keys() & _ignored_top_level())
    assert not dropped, (
        f"shared/mcp-connectors/.dockerignore drops {dropped}, which a service reads "
        "at runtime; a COPY of it would bake an empty or missing directory"
    )
