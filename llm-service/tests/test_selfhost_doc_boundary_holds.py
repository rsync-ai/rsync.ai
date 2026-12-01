"""The self-host boundary claims must stay true on disk.

Three doc claims landed together, and each is the kind that goes false silently:

  1. "Connector generation runs on a Docker Compose install, on your own LLM
     key; the Helm chart takes an uploaded spec only and keeps nothing."
     (v0.3.0. Before it, generation was stripped from every self-host image.)
     True because the quickstart's `tool-generator` runs the full generator
     from the community image, while the chart's runs the smaller
     `src.lifecycle.main` with an unshared connector catalog. Swap either
     entrypoint and the docs describe a stack nobody gets, with nothing failing.

  2. "`cors-locked` is defined but attached to nothing." A one-line
     `middlewares=` edit makes that false. CAPABILITIES.md used to make the
     opposite claim -- an active CORS allow-list -- for three months.

  3. `scripts/flip/delink-docs.sh` rewrites prose it verified present at
     authoring time. Its own miss check is FATAL, but it only ever runs on flip
     day; until then an entry can rot for weeks and the first symptom is the cut
     aborting. Assert the find-strings match TODAY instead.

Every census here asserts a non-zero floor first. A count of zero is not an
error, so a matcher that silently stops matching passes a subject-less test.
Stdlib only -- this runs in doc-links.yml's light venv.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

# Docs an operator reads on the way to building a connector. Not every file that
# mentions the endpoint: architecture/LLD docs describe the hosted pipeline and
# are correct to. These two are the ones the connector index points a
# self-hoster at, so these two must carry the caveat.
OPERATOR_CONNECTOR_DOCS = (
    "docs/connectors/developer-guide.md",
    "docs/connectors/reference.md",
)

BOUNDARY_DOC = "docs/deployment/self-host-feature-boundary.md"
QUICKSTART = "docker-compose.quickstart.yml"
HELM_GENERATION = "deploy/helm/rsync-ai/templates/apps/generation.yaml"
FULL_GENERATOR = "src.agents.tool_generator.service"
LIFECYCLE = "src.lifecycle.main"

# The self-host caveat has two halves, and a doc that describes generation must
# state both: generation needs the operator's own model key, and the Helm chart
# takes an uploaded spec only. Matched against whitespace-collapsed, lowercased
# text -- these docs hard-wrap, so "your own LLM\nkey" is the caveat plainly
# there and a raw substring check would miss it.
KEY_PATTERNS = (
    r"own llm key",
    r"own model key",
    r"needs a model key",
    r"your own model\b",
)
# Kubernetes/Helm, then the limit, inside one sentence: "[^.]" stops at the
# period, so a doc that names Helm in one sentence and a spec upload in an
# unrelated one does not count.
HELM_PATTERNS = (
    r"(?:kubernetes|helm)[^.]{0,120}?(?:spec upload only|uploaded spec only)",
)
# What makes a doc a subject: it tells the reader about generating a connector.
GENERATION_MENTION = (
    r"/v1/generate|/connectors/generate|generate_connector|connector generation"
)


def _flat(text: str) -> str:
    return " ".join(text.split()).lower()


def _states_key_caveat(text: str) -> bool:
    return any(re.search(p, _flat(text)) for p in KEY_PATTERNS)


def _states_helm_caveat(text: str) -> bool:
    return any(re.search(p, _flat(text)) for p in HELM_PATTERNS)


def _states_caveat(text: str) -> bool:
    return _states_key_caveat(text) and _states_helm_caveat(text)

# Phrases that record cors-locked as inert. Any one is enough.
UNATTACHED_PHRASES = (
    "attached to nothing",
    "affects no request",
    "unattached",
    "not attached",
)


def _tracked() -> set[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    return {p for p in out.split("\0") if p}


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def _generate_route_definitions() -> list[tuple[str, int]]:
    """Server-side definitions of the connector-generation route.

    A definition, not a mention: a FastAPI decorator whose path is the generate
    route. Callers (planner/) and prose keep mentioning it and must not count.
    """
    out = subprocess.run(
        [
            "git", "grep", "-n", "-E",
            r'@[a-z_]*router\.post\("/generate"',
            "--", "llm-service/src",
        ],
        cwd=REPO, capture_output=True, text=True,
    ).stdout
    hits = []
    for line in out.splitlines():
        path, lineno, _rest = line.split(":", 2)
        hits.append((path, int(lineno)))
    return hits


def _compose_service(compose: str, name: str) -> str:
    """One top-level compose service, cut out by indentation, comments dropped.

    Stdlib only (no YAML in doc-links.yml's venv). A service key sits at two
    spaces; its body is deeper, so the block ends at the next two-space key or
    at a top-level key. Comments go because a comment that names an entrypoint
    runs nothing.
    """
    lines = compose.splitlines()
    start = next(
        (i for i, l in enumerate(lines) if l.split("#", 1)[0].rstrip() == f"  {name}:"),
        None,
    )
    assert start is not None, f"no `{name}:` service in {QUICKSTART}"
    end = next(
        (
            i for i in range(start + 1, len(lines))
            if re.match(r"^  [A-Za-z0-9_-]+:", lines[i]) or re.match(r"^[A-Za-z]", lines[i])
        ),
        len(lines),
    )
    return "\n".join(
        l for l in lines[start:end] if not l.lstrip().startswith("#")
    )


# ---------------------------------------------------------------------------
# 1. Compose ships the full generator; the Helm chart ships the lifecycle only
# ---------------------------------------------------------------------------

def test_the_route_census_finds_the_definitions_at_all():
    """Floor. If the decorator shape changes, every assertion below goes vacuous."""
    hits = _generate_route_definitions()
    homes = {
        "tool_generator/agents/integration.py": "the full generator",
        "lifecycle/scaffold_routes.py": "the lifecycle's spec-only scaffolder",
        "agents/suggestions/": "suggestions (not a connector route; proves the matcher)",
    }
    missing = [
        f"{home} ({what})" for home, what in homes.items()
        if not any(home in p for p, _ in hits)
    ]
    assert not missing, (
        f"No generate route found in {missing}; found {hits}. The decorator "
        "pattern probably changed -- fix the matcher, do not delete the test."
    )


def test_the_route_matcher_discriminates():
    """Control: the matcher must not fire on a caller or on prose."""
    pattern = re.compile(r'@[a-z_]*router\.post\("/generate"')
    assert pattern.search('@router.post("/generate", dependencies=[])')
    assert pattern.search('@lifecycle_router.post("/generate")')
    # A caller, a doc line, and a neighbouring route must all fail to match.
    assert not pattern.search('requests.post(f"{URL}/v1/generate", json=payload)')
    assert not pattern.search("`POST http://tool-generator:5010/v1/generate`")
    assert not pattern.search('@lifecycle_router.post("/deploy")')


def test_compose_runs_the_full_generator_from_the_community_image():
    """The Docker Compose half of claim 1.

    The boundary doc and both connector guides tell a Compose self-hoster that a
    docs URL, a name or a GraphQL schema becomes a connector. That is only true
    while the quickstart's tool-generator runs the full generator; put it back
    on src.lifecycle.main and the stack takes an uploaded spec only.
    """
    block = _compose_service(_read(QUICKSTART), "tool-generator")
    assert "/llm-service-oss:" in block, (
        f"{QUICKSTART}'s tool-generator no longer runs the llm-service-oss image:\n{block}"
    )
    assert FULL_GENERATOR in block, (
        f"{QUICKSTART}'s tool-generator no longer runs {FULL_GENERATOR}. "
        f"{BOUNDARY_DOC} says a Docker Compose install generates connectors from "
        "a docs URL; update the docs or restore the entrypoint."
    )
    assert LIFECYCLE not in block


def test_the_full_generator_mounts_the_generate_route():
    """The entrypoint above serves POST /v1/generate from agents/integration.py."""
    service = _read("llm-service/src/agents/tool_generator/service.py")
    assert "register_agentic_routes(app)" in service, (
        f"{FULL_GENERATOR} no longer registers the agentic routes"
    )
    integration = _read("llm-service/src/agents/tool_generator/agents/integration.py")
    assert re.search(r'app\.include_router\(\s*router,\s*prefix="/v1"', integration), (
        "agents/integration.py no longer mounts its router under /v1"
    )


def test_the_helm_chart_runs_the_lifecycle_with_an_unshared_catalog():
    """The Kubernetes half of claim 1: "spec upload only, and nothing is kept".

    The chart's tool-generator runs src.lifecycle.main (the spec-only
    scaffolder) and sets RSYNC_CONNECTOR_CATALOG_SHARED=false, which makes
    DeploymentService refuse to save. Change either and the docs' Kubernetes
    caveat is stale -- update them in the same change.
    """
    chart = _read(HELM_GENERATION)
    rows = [l for l in chart.splitlines() if '"name" "tool-generator"' in l]
    assert len(rows) == 1, f"expected one tool-generator row in {HELM_GENERATION}, found {rows}"
    assert f'"{LIFECYCLE}"' in rows[0], (
        f"{HELM_GENERATION}'s tool-generator no longer runs {LIFECYCLE}: {rows[0].strip()}"
    )
    assert re.search(
        r'name:\s*RSYNC_CONNECTOR_CATALOG_SHARED\s*\n\s*value:\s*"false"', chart
    ), f"{HELM_GENERATION} no longer sets RSYNC_CONNECTOR_CATALOG_SHARED to \"false\""


def test_the_lifecycle_router_serves_deploy_and_nothing_else():
    """What the lifecycle entrypoint (the Helm chart's tool-generator) serves.

    src.lifecycle.main mounts lifecycle_router and the spec-only scaffold_router
    under /v1. The boundary doc's Kubernetes table lists /health, /version,
    POST /v1/deploy and the spec-only POST /v1/generate; a new lifecycle_router
    route would be served there unlisted.
    """
    src = _read("llm-service/src/agents/tool_generator/deployment/routes.py")
    paths = sorted(set(re.findall(r'@lifecycle_router\.\w+\(\s*"([^"]+)"', src)))
    assert paths == ["/deploy"], (
        f"lifecycle_router now declares {paths}. {BOUNDARY_DOC}'s Kubernetes "
        "table lists POST /v1/deploy as its only lifecycle route."
    )


# ---------------------------------------------------------------------------
# 2. The docs an operator reads still carry the caveat
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rel", OPERATOR_CONNECTOR_DOCS)
def test_operator_connector_docs_are_tracked(rel):
    assert rel in _tracked(), f"{rel} is untracked -- the guard's subject moved"


def test_the_operator_docs_still_describe_generation():
    """Floor for the test below, which skips a doc that no longer describes it."""
    subjects = [
        rel for rel in OPERATOR_CONNECTOR_DOCS
        if re.search(GENERATION_MENTION, _flat(_read(rel)))
    ]
    assert subjects, (
        f"neither of {OPERATOR_CONNECTOR_DOCS} mentions connector generation any "
        f"more (looked for {GENERATION_MENTION!r}); the caveat test has no subject"
    )


@pytest.mark.parametrize("rel", OPERATOR_CONNECTOR_DOCS)
def test_a_doc_that_describes_generation_states_the_self_host_caveat(rel):
    body = _read(rel)
    if not re.search(GENERATION_MENTION, _flat(body)):
        pytest.skip(f"{rel} no longer describes connector generation")
    assert _states_key_caveat(body), (
        f"{rel} describes connector generation without saying a self-hosted "
        f"install needs its own model key. Expected one of: {KEY_PATTERNS}"
    )
    assert _states_helm_caveat(body), (
        f"{rel} describes connector generation without saying the Helm chart "
        f"takes an uploaded spec only. Expected one of: {HELM_PATTERNS}"
    )


def test_the_caveat_matcher_discriminates():
    """Control: the old wording, half a caveat, or a split sentence must not pass."""
    # v0.2.0's wording -- generation hosted-only -- is not the v0.3.0 boundary.
    assert not _states_caveat("Step 1 is **not available in a self-hosted stack**.")
    assert not _states_caveat("Generate the connector source: POST /v1/generate")
    # Half a caveat is not the caveat.
    assert not _states_caveat("Generation runs on **your own LLM key**.")
    assert not _states_caveat("| ⚠️ Helm: spec upload only, not kept |")
    # Helm and the limit in different sentences.
    assert not _states_caveat(
        "It needs your own LLM key. We ship a Helm chart. Uploads: spec upload only."
    )
    # Both halves, in the wrapped forms the docs actually use.
    assert _states_caveat(
        "runs on **your own LLM\nkey**. The **Kubernetes (Helm)** chart takes an\n"
        "uploaded spec only and keeps nothing"
    )
    assert _states_caveat(
        "on a Docker Compose install; needs a model key |\n"
        "**Kubernetes (Helm chart): spec upload only, and nothing is kept.**"
    )


def test_the_boundary_doc_states_the_caveat_where_the_guides_link_to_it():
    body = _read(BOUNDARY_DOC)
    assert _states_caveat(body), (
        f"{BOUNDARY_DOC} is the target both connector guides defer to; it must "
        "state both halves of the caveat itself (own model key; Helm takes an "
        "uploaded spec only), not only link onward."
    )


def _slug(heading: str) -> str:
    """GitHub's heading -> anchor rule, enough of it for these docs."""
    s = heading.strip().lstrip("#").strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    return re.sub(r"\s+", "-", s)


def test_every_anchor_link_into_the_boundary_doc_resolves():
    """A doc link rots three ways; a renamed heading is the quiet one.

    Nothing fails when `#connector-generation-on-a-self-hosted-stack` stops
    existing -- the link just lands at the top of the page. (v0.3.0 renamed it
    from `#connector-generation-what-exactly-is-missing`.)
    """
    slugs = {
        _slug(l) for l in _read(BOUNDARY_DOC).splitlines() if l.startswith("#")
    }
    assert len(slugs) >= 5, f"only {len(slugs)} headings parsed out of {BOUNDARY_DOC}"

    linkers = [
        p for p in _tracked()
        if p.endswith(".md") and "self-host-feature-boundary.md#" in _read(p)
    ]
    assert linkers, (
        "no tracked doc anchor-links into the boundary doc; this test's subject "
        "is gone (the two connector guides linked into it when it was written)"
    )
    for rel in sorted(linkers):
        for anchor in re.findall(r"self-host-feature-boundary\.md#([\w-]+)", _read(rel)):
            assert anchor in slugs, (
                f"{rel} links to {BOUNDARY_DOC}#{anchor}, which is not a heading "
                f"in that file. Present: {sorted(slugs)}"
            )


# ---------------------------------------------------------------------------
# 3. cors-locked is still inert, and still documented as inert
# ---------------------------------------------------------------------------

def _traefik_attachments() -> list[str]:
    # YAML only. A traefik label has effect in a compose file or a chart
    # template and nowhere else -- and scanning wider swept up this test's own
    # control fixture below, which made the guard report its own fixture as the
    # defect. A census whose subject set is "every tracked file" is the wrong
    # subject set.
    out = subprocess.run(
        ["git", "grep", "-h", "-E",
         r"traefik\.http\.routers\.[a-z-]+\.middlewares=", "--", "*.yml", "*.yaml"],
        cwd=REPO, capture_output=True, text=True,
    ).stdout
    # Drop commented-out examples: deploy/traefik/dynamic.yml documents how an
    # operator would attach cors-locked, and a comment attaches nothing.
    return [l for l in out.splitlines() if not l.lstrip().startswith("#")]


def test_the_attachment_census_finds_routers_at_all():
    lines = _traefik_attachments()
    assert len(lines) >= 4, (
        f"found only {len(lines)} router middleware attachments; the label shape "
        "changed and the next test would pass vacuously"
    )


def test_the_attachment_matcher_discriminates():
    pattern = re.compile(r"traefik\.http\.routers\.[a-z-]+\.middlewares=")
    assert pattern.search(
        '- "traefik.http.routers.api.middlewares=security-headers@file"'
    )
    assert not pattern.search('- "traefik.http.routers.api.rule=Host(`x`)"')
    assert not pattern.search("  cors-locked:")
    # A commented example is not an attachment -- _traefik_attachments filters
    # these out, and this is the line in dynamic.yml that proved it must.
    commented = '    #   - "traefik.http.routers.api.middlewares=cors-locked@file"'
    assert pattern.search(commented), "matcher should still see the text"
    assert commented.lstrip().startswith("#"), "and the filter should drop it"


def test_cors_locked_is_attached_to_no_router():
    attached = [l for l in _traefik_attachments() if "cors-locked" in l]
    assert not attached, (
        "cors-locked is now attached to a router:\n  "
        + "\n  ".join(a.strip() for a in attached)
        + "\nThat is a real change, and it makes the CAPABILITIES.md row and "
          "deploy/traefik/dynamic.yml's comment wrong: both say it affects no "
          "request. Update them in the same commit -- and remember the origin "
          "list is empty, so attaching it blocks every cross-origin request."
    )


def test_capabilities_does_not_advertise_cors_locked_as_an_active_control():
    # The board is three files since 2026-09-24: the ✅ and 🔬 tables moved to docs/status/
    # (see docs/status/README.md). The row this guards is a ✅ one, so looking only in
    # CAPABILITIES.md would report it deleted the day it moved.
    board = ["CAPABILITIES.md", "docs/status/verified.md", "docs/status/untested.md"]
    present = [f for f in board if (REPO / f).exists()]
    if not present:
        pytest.skip(
            "the status board is absent -- removed by scripts/flip/excludes.txt. "
            "The two tests above still hold the actual control: nothing attaches "
            "cors-locked. This one only guards how that is written down."
        )
    rows = [
        l for f in present for l in _read(f).splitlines()
        if l.startswith("|") and "cors-locked" in l
    ]
    assert rows, (
        "no status-board row mentions cors-locked. It was corrected, not "
        "deleted -- a self-hoster reading the status board needs to know the "
        "middleware is an opt-in starting point, not a shipped control."
    )
    for row in rows:
        assert any(p in row.lower() for p in UNATTACHED_PHRASES), (
            "This CAPABILITIES.md row presents cors-locked without recording "
            f"that nothing attaches it:\n  {row.strip()[:160]}\n"
            f"Expected one of: {UNATTACHED_PHRASES}"
        )


# ---------------------------------------------------------------------------
# 4. delink-docs.sh's prose rewrites still match their targets
# ---------------------------------------------------------------------------

DELINK = "scripts/flip/delink-docs.sh"


def _rewrites() -> list[tuple[str, str, str]]:
    if not (REPO / DELINK).exists():
        # Removed by scripts/flip/excludes.txt:132 -- the flip tooling is private
        # and does not ship. This is read at COLLECTION time by the parametrize
        # below, so raising here does not fail one test: it aborts the whole
        # pytest session with exit 2 and takes every other suite in the run with
        # it. Measured on the materialised public tree: that plus one sibling was
        # enough to make 0 of doc-links.yml's 12 guards execute.
        #
        # Returning [] keeps this module's other sections alive. It cannot read as
        # a silent pass: both consumers below say out loud that the table is gone.
        return []
    lines = _read(DELINK).splitlines()
    starts = [i for i, l in enumerate(lines) if l.startswith("REWRITES = [")]
    assert len(starts) == 1, f"expected one REWRITES assignment, found {len(starts)}"
    # Bracket counting is wrong here: the find-strings are full of markdown
    # links and `- [ ]` checkboxes, so `[` inside a string literal derails it.
    # The list's terminator is a bare `]` in column 0, and there is exactly one.
    ends = [i for i in range(starts[0] + 1, len(lines)) if lines[i] == "]"]
    assert ends, f"no column-0 `]` closing REWRITES in {DELINK}"
    block = "\n".join(lines[starts[0] : ends[0] + 1]).split("=", 1)[1]
    return list(ast.literal_eval(block))


def test_the_rewrite_table_was_parsed():
    """Floor. A parse that yields nothing would make the sweep below vacuous."""
    if not (REPO / DELINK).exists():
        pytest.skip(f"{DELINK} is absent -- removed by scripts/flip/excludes.txt")
    entries = _rewrites()
    assert len(entries) >= 15, f"parsed only {len(entries)} REWRITES entries"
    assert all(len(e) == 3 for e in entries)


# The `or [...]` sentinel is the in-repo idiom for a parametrize whose source can
# legitimately be empty: zero cases render as "collected 0 items" for this test,
# which is indistinguishable from a pass. One named case is not.
@pytest.mark.parametrize(
    "idx",
    range(len(_rewrites())) or [pytest.param(-1, id="delink-script-absent")],
)
def test_each_rewrite_find_string_still_matches_its_target(idx):
    """delink-docs.sh's own miss check is FATAL -- but only on flip day.

    Between now and then a source line can be reworded by any unrelated PR, and
    the first symptom would be the public cut aborting mid-run.
    """
    if idx < 0:
        pytest.skip(f"{DELINK} is absent -- removed by scripts/flip/excludes.txt")
    rel, find, _replace = _rewrites()[idx]
    assert rel in _tracked(), f"REWRITES entry {idx} names untracked file {rel}"
    body = _read(rel)
    count = body.count(find)
    assert count == 1, (
        f"REWRITES entry {idx} for {rel} matches {count} times, expected exactly 1.\n"
        f"find: {find[:120]!r}\n"
        "Flip day would abort here. Re-read the file and update the entry -- and "
        "if the sentence no longer needs surgery, delete the entry."
    )
