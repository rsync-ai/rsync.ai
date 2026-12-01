#!/usr/bin/env bash
# Proves the two PUBLISHED llm-service images ship exactly what they claim --
# everything they need, and nothing they must not carry.
#
# TWO images are published from llm-service/, and both need this proof:
#
#   llm-service-oss     <- Dockerfile.community   the /chat gateway, the planner
#                                                 and (v0.3.0+) the AI connector
#                                                 generator. The image every
#                                                 self-host user pulls, and by far
#                                                 the LARGER COPY surface.
#   connector-lifecycle <- Dockerfile.oss         the connector deploy runtime plus
#                                                 the deterministic renderer. A
#                                                 strict subset: may ship less than
#                                                 the community image, never more.
#
# Until v0.3.0 this script proved the opposite of half of what it proves now: the
# public cut stripped the AI generator (llm-service/oss-strip-list.txt), and this
# was the runtime proof that no image carried it. The generator ships publicly
# now, so the community image MUST carry it, config included -- and the things
# that still must never ship are the ones no image has a use for: the learned-API
# data a running generator writes, any .env file, and the test suites.
#
# tests/test_oss_image_boundary.py reasons about COPY *lines*; it cannot see what
# a pip install, a base-layer file or a transitive copy actually put on disk. That
# is what this script is for, so it must cover both images.
#
# Checks, per image:
#   A  no learned-API data anywhere in the image, and no .env file under /app
#   B  every must-be-absent path is absent under /app
#   C  layer audit (docker cp): the yaml/yml/jsonl under /app/src is EXACTLY the
#      tracked generator config (community) or nothing at all (lifecycle)
#   D  every entrypoint module the image runs imports
#   E  buildx present/absent as that image intends
#   F  POSITIVE CONTROL: the packages the image is supposed to ship are there
#   G  the deterministic renderer renders a connector, offline
#
# F is not a formality. A and B are ABSENCE checks, and an image that failed to
# copy anything at all would pass both. Without F, "the build silently shipped an
# empty /app" and "the image is clean" are the same green result.
#
# SCOPE: these checks do NOT POST /v1/deploy, so they do NOT prove the lifecycle
# image can actually deploy a connector at runtime (they would stay green even if
# the `docker` Python SDK were missing -- the F1 "Docker not available"
# dead-on-arrival). For that runtime proof, run the companion
# scripts/oss-deploy-smoke.sh, which stands up the lifecycle container and drives
# a real /v1/deploy to a running connector.
#
# Usage:  bash scripts/oss-leak-proof-test.sh
#
# Env: LEAKTEST_TAG_SUFFIX -- appended to both build tags. CI sets it from the run
# id so two concurrent runs cannot collide on one tag. It exists because the fix
# for that collision used to be a repository-wide GitHub `concurrency` group, and
# a group holds exactly ONE pending job: a third queued run CANCELS the second,
# which renders as a red X on the PR and is indistinguishable from a real leak.
# Measured over 60 ci.yml runs before this was removed: 12 of 53 non-skipped runs
# of this job were cancelled with zero steps executed. Unique tags let the mutex go.
set -uo pipefail

CTX="llm-service"
FAIL=0
say()  { printf '\n=== %s ===\n' "$1"; }
head2() { printf '\n########## %s ##########\n' "$1"; }
ok()   { printf '  ✓ %s\n' "$1"; }
bad()  { printf '  ✗ %s\n' "$1"; FAIL=1; }

cd "$(git rev-parse --show-toplevel)" || exit 1

# ── the data files the community image must ship, read from git ───────────────
# Every tracked yaml/yml/jsonl under src/ outside the test suites (which
# .dockerignore keeps out of every image). Today that is the generator's six
# config files. Read, not hand-copied: a seventh config file extends check C for
# free, and a renamed one moves with its rename instead of decaying into a
# check for a name nothing uses.
TRACKED_DATA=$(git ls-files -- "$CTX/src" \
  | grep -E '\.(ya?ml|jsonl)$' \
  | grep -v "^$CTX/src/agents/tool_generator/tests/" \
  | sed "s|^$CTX/||" | sort)
# An empty list would make check C's community half a comparison of nothing with
# nothing. The generator cannot route a single vendor without its config, so an
# empty read is a broken parse or a gutted tree -- never a clean state.
if [ -z "$TRACKED_DATA" ]; then
  echo "FATAL: no tracked yaml/yml/jsonl under $CTX/src -- the generator config is gone,"
  echo "       or this read broke. Refusing to run: check C would compare nothing with nothing."
  exit 1
fi

# Absent from BOTH images. tests/ and the generator's own suites are dockerignored;
# data/ is where a running generator writes learned_apis.jsonl
# (src/agents/tool_generator/utils/vendor_registry.py, plus its dated rotations), so
# a local checkout that ran one has files there that must never reach a published
# layer.
COMMON_ABSENT='tests src/agents/tool_generator/tests src/agents/tool_generator/data'

# ── per-image expectations ────────────────────────────────────────────────────
# Fields: dockerfile | tag | entrypoint modules | buildx | extra-absent | C | must-ship
#
# buildx: the lifecycle image builds connectors just-in-time and holds the docker
# socket, so it needs the CLI. The community image never builds one -- its
# generator hands every build to connector-deployer over DEPLOYER_URL -- and says
# so in Dockerfile.community. Asserting its ABSENCE keeps that honest: picking up
# docker-ce-cli there would be both bloat and a privilege surface, and nothing
# else in the repo would notice.
run_image() {
  local dockerfile="$1" tag="$2" entries="$3" want_buildx="$4" extra_absent="$5" c_expect="$6" must_ship="$7"
  # Run-scoped so concurrent runs never share a tag (see LEAKTEST_TAG_SUFFIX above).
  # `:-` keeps this safe under `set -u` when the variable is unset, which is the
  # local-developer case: the tags then read exactly as they always have.
  local img="rsync-oss-leaktest:${tag}${LEAKTEST_TAG_SUFFIX:-}"

  head2 "$tag  ($dockerfile)"

  say "BUILD"
  # `legal` = the repo root (the cwd, see the cd above), for `COPY --from=legal THIRD_PARTY_NOTICES.md`.
  docker build --build-context legal=. -f "$CTX/$dockerfile" -t "$img" "$CTX" >/dev/null || { bad "build failed"; return; }
  ok "built $img"

  # Every scan below runs --user root ON PURPOSE.
  #
  # Both Dockerfiles end with a non-root USER, so a scan at the image's default
  # user cannot read /root -- and `2>/dev/null` then swallows the "Permission
  # denied" that would have said so. Measured on these images: the app user sees
  # 24 fewer paths than root in the community image (all under /root, including a
  # surviving /root/.cache/pip) and 5 fewer in the lifecycle image. A file left in
  # /root would therefore be invisible to this test and the test would print a
  # clean pass. Scanning as root is what makes "absent from the image" a
  # statement about the image rather than about the app user's permissions.
  say "A: no learned-API data anywhere, no .env under /app (scanned as root)"
  local found
  found=$(docker run --rm --user root --entrypoint sh "$img" -c '
    find / -xdev -name "learned_apis*.jsonl" 2>/dev/null
    find /app \( -name ".env" -o -name ".env.*" \) ! -name "*.example" 2>/dev/null')
  if [ -z "$found" ]; then ok "no learned-API data or .env file in image"; else bad "present:"; echo "$found"; fi

  say "B: must-be-absent paths absent under /app"
  local leaks
  # $COMMON_ABSENT and $extra_absent are word lists: no entry holds a space.
  leaks=$(docker run --rm --user root --entrypoint sh "$img" -c '
    for p in "$@"; do [ -e "/app/$p" ] && echo "PRESENT:$p"; done; exit 0' _ $COMMON_ABSENT $extra_absent)
  if [ -n "$leaks" ]; then
    bad "paths this image must not carry:"; echo "$leaks"
  else
    ok "none of: $COMMON_ABSENT $extra_absent"
  fi

  say "C: layer audit (docker cp) — yaml/yml/jsonl under /app/src is exactly the expected set ($c_expect)"
  # Not a second pass of check A: C catches a data file arriving under a name
  # nothing here knows, and a config file that failed to arrive. Community must
  # carry exactly TRACKED_DATA; lifecycle, whose renderer reads no config, none.
  #
  # Adding a legitimate config file under a shipped package needs no edit here --
  # TRACKED_DATA is read from git. An untracked yaml in a local checkout shows up
  # as EXTRA, which is the point: it would ship.
  local cid tmp audit want extra short
  cid=$(docker create "$img")
  tmp=$(mktemp -d)
  docker cp "$cid":/app/src "$tmp/src" >/dev/null 2>&1
  docker rm -v "$cid" >/dev/null
  if [ ! -d "$tmp/src" ]; then
    bad "docker cp of /app/src failed -- nothing to audit"
  else
    audit=$(find "$tmp/src" \( -name '*.yaml' -o -name '*.yml' -o -name '*.jsonl' \) 2>/dev/null \
            | sed "s|^$tmp/||" | sort)
    want=""
    [ "$c_expect" = tracked ] && want="$TRACKED_DATA"
    extra=$(comm -23 <(printf '%s\n' "$audit" | sed '/^$/d') <(printf '%s\n' "$want" | sed '/^$/d'))
    short=$(comm -13 <(printf '%s\n' "$audit" | sed '/^$/d') <(printf '%s\n' "$want" | sed '/^$/d'))
    if [ -z "$extra" ] && [ -z "$short" ]; then
      ok "exactly the expected set ($(printf '%s\n' "$want" | sed '/^$/d' | wc -l | tr -d ' ') files)"
    fi
    if [ -n "$extra" ]; then bad "yaml/yml/jsonl in the image that git does not ship:"; echo "$extra"; fi
    if [ -n "$short" ]; then bad "tracked config missing from the image:"; echo "$short"; fi
  fi
  rm -rf "$tmp"

  say "D: every entrypoint the image runs imports"
  local entry
  for entry in $entries; do
    if docker run --rm --entrypoint sh "$img" -c "cd /app && python -c 'import $entry; print(1)'" 2>/dev/null | grep -q '^1$'; then
      ok "import $entry succeeds"
    else
      bad "import $entry FAILED — that service cannot start"
      docker run --rm --entrypoint sh "$img" -c "cd /app && python -c 'import $entry'" 2>&1 | tail -5
    fi
  done

  say "E: buildx expected $want_buildx"
  if docker run --rm --entrypoint docker "$img" buildx version >/dev/null 2>&1; then
    if [ "$want_buildx" = present ]; then ok "buildx available"
    else bad "buildx PRESENT but this image never builds a connector (Dockerfile.community) — docker-ce-cli has crept in"; fi
  else
    if [ "$want_buildx" = absent ]; then ok "buildx absent, as intended"
    else bad "buildx missing — /v1/deploy JIT builds would fail"; fi
  fi

  say "F: positive control — the image actually shipped what it must"
  local missing
  missing=$(docker run --rm --user root --entrypoint sh "$img" -c '
    for p in "$@"; do [ -e "/app/$p" ] || echo "MISSING:$p"; done; exit 0' _ $must_ship)
  if [ -n "$missing" ]; then
    bad "the image is missing paths it is supposed to ship — the absence checks above may have passed vacuously:"
    echo "$missing"
  else
    ok "all expected paths present (checks A and B were not vacuous)"
  fi

  say "G: the deterministic renderer actually renders, offline, in this image"
  # Check F proves the renderer's FILES are present; this proves it RUNS.
  #
  # The three libraries the renderer needs -- jinja2 (templates), packaging
  # (schemas/versioning) and pyyaml (YAML specs) -- are all reached through
  # imports inside a request handler, not at module scope. So check D's
  # `import <entry>` succeeds with every one of them missing: the service boots,
  # reports healthy, and 500s on the first POST /v1/generate. Rendering a real
  # connector here is the only check in this script that can fail for a missing
  # renderer dependency.
  #
  # Offline by construction: the pipeline makes no outbound call -- an OpenAPI
  # document in, a connector out. A render that starts reaching the network is
  # itself the finding.
  local render
  render=$(docker run --rm -i --entrypoint sh "$img" -c 'cd /app && python -' <<'RENDERPROBE' 2>&1
import yaml
from src.agents.tool_generator.scaffold.openapi_to_spec import openapi_to_connector_spec
from src.agents.tool_generator.schemas.spec import ConnectorSpec
from src.agents.tool_generator.generator.builder import ConnectorBuilder

DOC = "\n".join([
    "openapi: 3.0.0",
    "info: {title: Leaktest API, version: '1.0'}",
    "servers: [{url: 'https://api.example.com'}]",
    "paths:",
    "  /widgets:",
    "    get: {operationId: listWidgets, responses: {'200': {description: ok}}}",
    "  /widgets/{widgetId}:",
    "    get: {operationId: getWidget, responses: {'200': {description: ok}}}",
])

report = openapi_to_connector_spec(yaml.safe_load(DOC), name="leaktest_api", category="api_saas")
spec = ConnectorSpec(**report.spec)
generated = ConnectorBuilder().build(spec)
assert generated.is_valid, generated.validation_errors
assert spec.class_name == "LeaktestApiConnector", spec.class_name
assert ("class %s" % spec.class_name) in generated.code, "rendered code has no connector class"
assert report.resource_count >= 1, report.resource_count
print("RENDER_OK", spec.class_name, report.resource_count, len(generated.code))
RENDERPROBE
)
  if echo "$render" | grep -q '^RENDER_OK '; then
    ok "rendered a connector offline: $(echo "$render" | grep '^RENDER_OK ')"
  else
    bad "the shipped renderer could not render — /v1/generate is dead in this image"
    echo "$render" | tail -15
  fi
}

# community image: the gateway, the planner and the whole AI connector generator
# (service, agents, config, prompts); must NOT have buildx.
run_image Dockerfile.community community \
  'src.gateway.main src.agents.planner.service src.agents.tool_generator.service' \
  absent \
  '' \
  tracked \
  'src/gateway src/agents/planner src/utils prompts/chat prompts/tool_generator
   src/agents/tool_generator/service.py src/agents/tool_generator/agents
   src/agents/tool_generator/config/vendor_apis.yaml
   src/agents/tool_generator/config/auth_rules.yaml
   src/agents/tool_generator/config/capability_rules.yaml
   src/agents/tool_generator/deployment
   src/agents/tool_generator/contracts src/agents/tool_generator/generator
   src/agents/tool_generator/scaffold src/agents/tool_generator/schemas
   src/agents/tool_generator/templates src/agents/tool_generator/validation'

# lifecycle image: strict subset -- the gateway, planner, prompts and the AI
# generator that the community image legitimately ships must NOT be here; buildx
# must be. The renderer subtrees are listed because POST /v1/generate is served
# from this image; leaving them out would let check B pass for the boring reason
# that almost nothing shipped.
run_image Dockerfile.oss lifecycle \
  'src.lifecycle.main' \
  present \
  'src/gateway src/agents/planner prompts src/agents/tool_generator/service.py
   src/agents/tool_generator/agents src/agents/tool_generator/config' \
  none \
  'src/lifecycle src/agents/tool_generator/deployment src/utils/connector_paths.py
   src/utils/spec_limits.py src/agents/tool_generator/contracts src/agents/tool_generator/generator
   src/agents/tool_generator/scaffold src/agents/tool_generator/schemas
   src/agents/tool_generator/templates src/agents/tool_generator/validation'

say "RESULT"
if [ "$FAIL" = 0 ]; then
  echo "  ✅ PASS — both published llm-service images ship what they claim: the community"
  echo "     image the whole generator and its config, the lifecycle image a strict subset;"
  echo "     neither carries learned-API data, a .env file or a test suite; both are"
  echo "     non-empty, carry the build tooling they each intend, and render a connector."
  echo "     (Check G runs the renderer; every other check is presence or import only."
  echo "      Nothing here POSTs /v1/deploy or /v1/generate over HTTP — for the runtime"
  echo "      deploy proof, run scripts/oss-deploy-smoke.sh.)"
else
  echo "  ❌ FAIL — see above"
fi
exit "$FAIL"
