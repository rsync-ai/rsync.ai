"""
ResourceSynthesizer

Generates a curated list of safe syncable collections (resources) for API/SaaS connectors.

Combines multiple sources in priority order:
1. Context7 structured endpoints (high trust)
2. Deterministic doc-text path extraction (medium trust)
3. Tiered fallbacks (low trust; controlled)

Applies safety filtering via PathClassifier and version selection via VersionSelector.

VERSION: 1.0.0
"""

import re
import os
import yaml
import logging
import json
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass
from pathlib import Path

from .path_classifier import PathClassifier, PathClassification
from .version_selector import VersionSelector, VersionSelection
from .authoritative_scorer import AuthoritativeScorer, AuthoritativenessScore

logger = logging.getLogger(__name__)


@dataclass
class ResourceCandidate:
    """A candidate resource for synthesis"""
    name: str
    endpoint: str
    id_field: str
    source: str  # "context7_structured", "doc_text", "fallback"
    confidence: float
    classification: Optional[PathClassification] = None
    method: str = "GET"
    description: str = ""


@dataclass
class SynthesisResult:
    """Result of resource synthesis"""
    resources: List[Dict[str, Any]]  # Final curated resource list
    authoritativeness: AuthoritativenessScore
    version_selection: Optional[VersionSelection]
    candidates_total: int
    candidates_accepted: int
    candidates_rejected: int
    reasons: List[str]


class ResourceSynthesizer:
    """
    Synthesizes curated resources from multiple sources with safety filtering.
    
    Core pipeline:
    1. Collect candidates from all sources
    2. Apply PathClassifier confidence scoring
    3. Group by version and select best version set
    4. Rank and select top N
    5. Apply authoritativeness-based validation tier
    """
    
    MAX_RESOURCES = 20
    MIN_RESOURCES = 3
    # Action-like suffixes frequently appear in docs/OpenAPI but should not become "table names".
    # Examples: /persons/getAll, /deals/getSummary, /organizations/search
    # We normalize these to the collection path (/persons, /deals, /organizations) and name by entity.
    _ACTION_SUFFIXES = {
        "getall",
        "list",
        "search",
        "query",
        "getsummary",
        "summary",
        "add",
        "create",
        "update",
        "delete",
        "remove",
        "upsert",
    }
    _ACTION_PREFIX_RE = re.compile(r"^(get|list|search|query|create|add|update|delete|remove|upsert)[a-z0-9_]*$")
    
    def __init__(
        self,
        path_classifier: Optional[PathClassifier] = None,
        version_selector: Optional[VersionSelector] = None,
        authoritative_scorer: Optional[AuthoritativeScorer] = None,
        fallback_config_path: Optional[str] = None,
    ):
        """
        Initialize synthesizer.
        
        Args:
            path_classifier: PathClassifier instance (created if None)
            version_selector: VersionSelector instance (created if None)
            authoritative_scorer: AuthoritativeScorer instance (created if None)
            fallback_config_path: Path to resource_fallbacks.yaml (optional)
        """
        self.path_classifier = path_classifier or PathClassifier()
        self.version_selector = version_selector or VersionSelector()
        self.authoritative_scorer = authoritative_scorer or AuthoritativeScorer()
        self.fallback_config = self._load_fallback_config(fallback_config_path)
    
    def _load_fallback_config(self, config_path: Optional[str] = None) -> Dict[str, Any]:
        """Load fallback resource configuration"""
        if not config_path:
            config_dir = Path(__file__).parent.parent / "config"
            config_path = str(config_dir / "resource_fallbacks.yaml")
        
        if not os.path.exists(config_path):
            logger.warning(f"Fallback config not found: {config_path}, using empty")
            return {"api_specific_allowlists": {}, "category_defaults": {}, "generic_patterns": []}
        
        try:
            with open(config_path, 'r') as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            logger.error(f"Failed to load fallback config: {e}")
            return {"api_specific_allowlists": {}, "category_defaults": {}, "generic_patterns": []}
    
    def synthesize(
        self,
        api_name: str,
        doc_api_endpoints: List[Dict[str, Any]],
        doc_auth_info: Optional[Dict[str, Any]],
        doc_text: str,
        doc_length: int,
        doc_source: str = "context7",
        doc_metadata: Optional[Dict[str, Any]] = None,
        category: Optional[str] = None,
        api_category_hint: Optional[str] = None,  # e.g., "crm", "ecommerce"
    ) -> SynthesisResult:
        """
        Synthesize curated resources from all available sources.
        
        Args:
            api_name: API name (e.g., "pipedrive")
            doc_api_endpoints: Structured endpoints from Context7
            doc_auth_info: Auth info from Context7
            doc_text: Full documentation text
            doc_length: Length of documentation
            doc_source: Source of documentation
            doc_metadata: Additional metadata
            category: Connector category (e.g., "api_saas")
            api_category_hint: API category hint (e.g., "crm", "ecommerce")
        
        Returns:
            SynthesisResult with curated resources and metadata
        """
        doc_metadata = doc_metadata or {}
        reasons = []
        api_name_safe = (api_name or "").strip().lower()
        
        # Step 1: Score authoritativeness
        authoritativeness = self.authoritative_scorer.score(
            doc_api_endpoints=doc_api_endpoints,
            doc_auth_info=doc_auth_info,
            doc_length=doc_length,
            doc_source=doc_source,
            doc_metadata=doc_metadata,
            category=category,
        )
        
        reasons.extend(authoritativeness.reasons)
        logger.info(json.dumps({
            "event": "toolgen.resource_synthesis.authoritativeness",
            "api": api_name_safe,
            "tier": authoritativeness.tier,
            "score": round(float(authoritativeness.score), 4),
            "doc_source": doc_source,
            "doc_length": int(doc_length or 0),
            "has_structured_endpoints": bool(doc_api_endpoints),
            "api_category_hint": (api_category_hint or ""),
        }))
        
        # Step 2: Collect candidates from all sources
        candidates = []
        
        # Source 1: Context7 structured endpoints
        if doc_api_endpoints:
            c7_candidates = self._extract_from_context7(doc_api_endpoints)
            candidates.extend(c7_candidates)
            reasons.append(f"Collected {len(c7_candidates)} candidates from Context7 structured endpoints")
        
        # Source 2: Doc text extraction (if doc is substantial)
        if doc_text and doc_length > 500:
            doc_candidates = self._extract_from_doc_text(doc_text)
            # Fail-closed behavior for authoritative docs:
            # When Context7 structured endpoints are deemed authoritative, do NOT allow doc-text
            # extraction to introduce endpoints that are not present in the structured endpoint set.
            # This prevents generation-time contradictions (and runtime failures) due to doc parsing noise.
            if authoritativeness.tier == "authoritative" and doc_api_endpoints:
                def _norm(p: str) -> str:
                    p = (p or "").strip()
                    if not p:
                        return ""
                    if "://" in p:
                        # strip base url if present
                        try:
                            p = p.split("://", 1)[1]
                            p = p.split("/", 1)[1] if "/" in p else ""
                            p = "/" + p
                        except Exception:
                            pass
                    if not p.startswith("/"):
                        p = "/" + p
                    if len(p) > 1 and p.endswith("/"):
                        p = p[:-1]
                    return p

                structured_paths = set()
                for ep in doc_api_endpoints:
                    if not isinstance(ep, dict):
                        continue
                    structured_paths.add(_norm(str(ep.get("path") or "")))

                before = len(doc_candidates)
                doc_candidates = [c for c in doc_candidates if _norm(c.endpoint) in structured_paths]
                reasons.append(
                    f"Authoritative docs: filtered doc-text candidates to structured subset ({before} -> {len(doc_candidates)})"
                )
            candidates.extend(doc_candidates)
            reasons.append(f"Collected {len(doc_candidates)} candidates from doc text extraction")
        
        # Source 3: Tiered fallbacks (based on authoritativeness)
        fallback_candidates = self._get_fallback_resources(
            api_name=api_name,
            api_category_hint=api_category_hint,
            authoritativeness_tier=authoritativeness.tier,
        )
        if fallback_candidates:
            candidates.extend(fallback_candidates)
            reasons.append(f"Added {len(fallback_candidates)} fallback candidates (tier={authoritativeness.tier})")
        
        reasons.append(f"Total candidates collected: {len(candidates)}")

        # Step 2.5: De-duplicate candidates across sources (same endpoint+method)
        # Context7 structured + doc-text extraction frequently overlap; keep the best candidate.
        candidates = self._dedupe_candidates(candidates)
        reasons.append(f"After dedupe: {len(candidates)} unique candidates")
        
        # Step 3: Apply PathClassifier scoring
        classified_candidates = []
        for candidate in candidates:
            all_paths = [c.endpoint for c in candidates]
            classification = self.path_classifier.classify(
                path=candidate.endpoint,
                method=candidate.method,
                description=candidate.description,
                all_paths=all_paths,
            )
            
            candidate.classification = classification
            candidate.confidence = min(candidate.confidence, classification.confidence)
            classified_candidates.append(candidate)
            
            # Log classification decision
            if classification.is_safe:
                logger.debug(f"  ✅ {candidate.endpoint}: confidence={classification.confidence:.2f}")
            else:
                logger.debug(f"  ❌ {candidate.endpoint}: confidence={classification.confidence:.2f} (rejected)")
        
        # Step 4: Filter by confidence threshold
        safe_candidates = [c for c in classified_candidates if c.classification.is_safe]
        rejected_count = len(candidates) - len(safe_candidates)
        
        reasons.append(f"After safety filtering: {len(safe_candidates)} safe, {rejected_count} rejected")
        logger.info(json.dumps({
            "event": "toolgen.resource_synthesis.filtered",
            "api": api_name_safe,
            "candidates_total": int(len(candidates)),
            "candidates_safe": int(len(safe_candidates)),
            "candidates_rejected": int(rejected_count),
            "api_category_hint": (api_category_hint or ""),
            "authoritative_tier": authoritativeness.tier,
        }))
        
        # Step 5: Version selection (if endpoints have versioning)
        version_selection = None
        if safe_candidates:
            # Build endpoint dicts for version selector
            endpoint_dicts = [
                {"path": c.endpoint, "method": c.method, "name": c.name}
                for c in safe_candidates
            ]
            safe_paths = [c.endpoint for c in safe_candidates]
            
            version_selection = self.version_selector.select_version(endpoint_dicts, safe_paths)
            reasons.extend(version_selection.reasons)
            logger.info(json.dumps({
                "event": "toolgen.resource_synthesis.version_selection",
                "api": api_name_safe,
                "selected_version": version_selection.selected_version,
                "selected_endpoints": int(len(version_selection.selected_endpoints or [])),
            }))
            
            # Filter candidates to selected version
            if version_selection.selected_version != "unversioned":
                selected_paths = {ep.get("path") for ep in version_selection.selected_endpoints}
                safe_candidates = [c for c in safe_candidates if c.endpoint in selected_paths]
                reasons.append(f"After version selection: {len(safe_candidates)} resources")
        
        # Step 6: Rank and select top N
        ranked_candidates = self._rank_candidates(safe_candidates)
        selected_candidates = ranked_candidates[:self.MAX_RESOURCES]
        
        # Step 7: Convert to resource dicts
        final_resources = []
        for candidate in selected_candidates:
            final_resources.append({
                "name": candidate.name,
                "endpoint": candidate.endpoint,
                "id_field": candidate.id_field,
                "supports_list": True,
                "supports_get": True,
                "supports_create": False,  # Conservative default
                "supports_update": False,
                "supports_delete": False,
                "pagination_type": "offset",  # Default; will be refined by Architect
                "pagination_param": "offset",
                "limit_param": "limit",
                "max_page_size": 100,
                "confidence": candidate.confidence,
                "source": candidate.source,
            })
        
        reasons.append(f"Final resource count: {len(final_resources)}")
        logger.info(json.dumps({
            "event": "toolgen.resource_synthesis.final",
            "api": api_name_safe,
            "final_resources": int(len(final_resources)),
            "resource_names": [r.get("name") for r in final_resources[:10]],
            "api_category_hint": (api_category_hint or ""),
            "authoritative_tier": authoritativeness.tier,
        }))
        
        return SynthesisResult(
            resources=final_resources,
            authoritativeness=authoritativeness,
            version_selection=version_selection,
            candidates_total=len(candidates),
            candidates_accepted=len(safe_candidates),
            candidates_rejected=rejected_count,
            reasons=reasons,
        )

    # ---------------------------------------------------------------------
    # Normalization helpers
    # ---------------------------------------------------------------------

    def _normalize_path(self, path: str) -> str:
        """
        Normalize an API path for resource synthesis.

        - Strip scheme/host if present
        - Strip query string / fragment
        - Convert doc-style placeholders like [id] -> {id}
        - Ensure it starts with "/"
        - Trim trailing "/" (except root)
        """
        p = (path or "").strip()
        if not p:
            return ""

        # Strip base URL if present (best-effort)
        if "://" in p:
            try:
                p = p.split("://", 1)[1]
                p = p.split("/", 1)[1] if "/" in p else ""
                p = "/" + p if p else ""
            except Exception:
                pass

        # Strip query string and fragment
        p = p.split("?", 1)[0].split("#", 1)[0]

        # Convert doc placeholder [id] -> {id}
        p = re.sub(r"\[([A-Za-z0-9_]+)\]", r"{\1}", p)

        if not p.startswith("/"):
            p = "/" + p
        if len(p) > 1 and p.endswith("/"):
            p = p[:-1]
        return p

    def _dedupe_candidates(self, candidates: List[ResourceCandidate]) -> List[ResourceCandidate]:
        """
        De-duplicate candidates by (method, endpoint).

        Strategy:
        - Prefer higher initial confidence.
        - Break ties by source priority (Context7 > doc_text > fallbacks).
        - If names differ, prefer the one with a more specific name (longer token count).
        """
        if not candidates:
            return []

        source_priority = {
            "context7_structured": 3,
            "doc_text": 2,
            "fallback_tier1_api_specific": 2,
            "fallback_tier2_category": 1,
            "fallback_tier3_generic": 0,
        }

        best: Dict[Tuple[str, str], ResourceCandidate] = {}

        def name_specificity(n: str) -> int:
            toks = [t for t in re.split(r"[_\\-\\s]+", (n or "").strip().lower()) if t]
            return len(toks)

        for c in candidates:
            key = (str(c.method or "GET").upper(), str(c.endpoint or ""))
            if key not in best:
                best[key] = c
                continue

            cur = best[key]
            # Compare confidence
            if c.confidence > cur.confidence:
                best[key] = c
                continue
            if c.confidence < cur.confidence:
                continue

            # Tie-break by source
            if source_priority.get(c.source, 0) > source_priority.get(cur.source, 0):
                best[key] = c
                continue
            if source_priority.get(c.source, 0) < source_priority.get(cur.source, 0):
                continue

            # Tie-break by name specificity
            if name_specificity(c.name) > name_specificity(cur.name):
                best[key] = c

        return list(best.values())
    
    def _extract_from_context7(self, endpoints: List[Dict[str, Any]]) -> List[ResourceCandidate]:
        """Extract candidates from Context7 structured endpoints"""
        candidates = []
        
        for ep in endpoints:
            if not isinstance(ep, dict):
                continue
            path = ep.get("path", "")
            method = ep.get("method", "GET")
            description = ep.get("description", "")
            
            if not path:
                continue

            norm_path = self._normalize_path(str(path))
            if not norm_path:
                continue

            # Normalize action-suffix paths like /persons/getAll -> /persons
            norm_path = self._normalize_collection_path(norm_path)
            
            # Derive resource name from path
            name = self._derive_resource_name(norm_path)
            
            candidates.append(ResourceCandidate(
                name=name,
                endpoint=norm_path,
                id_field="id",
                source="context7_structured",
                confidence=1.0,  # Will be refined by classifier
                method=method,
                description=description,
            ))
        
        return candidates
    
    def _extract_from_doc_text(self, doc_text: str) -> List[ResourceCandidate]:
        """Extract candidates from documentation text using deterministic patterns"""
        candidates = []
        
        # Pattern 1: GET <url-or-path>
        # Accept:
        # - full URLs (e.g. https://www.zohoapis.com/crm/v2/Leads)
        # - leading-slash paths (e.g. /crm/v2/Leads)
        # - uppercase segments, path params ({id}) and doc placeholders ([id])
        # - optional query strings (stripped by _normalize_path)
        #
        # Note: We normalize + filter afterward, so it's OK if we capture a bit of noise.
        http_pattern = r'(?:GET|get)\s+(\S+)'
        matches = re.findall(http_pattern, doc_text, re.MULTILINE)
        
        seen = set()
        for path in matches:
            norm_path = self._normalize_path(str(path))
            if not norm_path:
                continue
            norm_path = self._normalize_collection_path(norm_path)
            if norm_path in seen:
                continue
            seen.add(norm_path)
            
            name = self._derive_resource_name(norm_path)
            
            candidates.append(ResourceCandidate(
                name=name,
                endpoint=norm_path,
                id_field="id",
                source="doc_text",
                confidence=0.7,  # Medium trust; doc text can be noisy
                method="GET",
                description="",
            ))
        
        return candidates
    
    def _get_fallback_resources(
        self,
        api_name: str,
        api_category_hint: Optional[str],
        authoritativeness_tier: str,
    ) -> List[ResourceCandidate]:
        """
        Get fallback resources based on authoritativeness tier.
        
        Tier 1 (API-specific): Only for known APIs
        Tier 2 (Category defaults): For category-recognized APIs when auth < 0.5
        Tier 3 (Generic): Empty by default (prefer fail-closed)
        """
        candidates = []
        
        # Tier 1: API-specific allowlist (if authoritative/partial)
        if authoritativeness_tier in ("authoritative", "partial"):
            api_specific = self.fallback_config.get("api_specific_allowlists", {}).get(api_name, [])
            for res in api_specific:
                candidates.append(ResourceCandidate(
                    name=res["name"],
                    endpoint=res["endpoint"],
                    id_field=res.get("id_field", "id"),
                    source="fallback_tier1_api_specific",
                    confidence=0.9,  # High trust for known APIs
                    method="GET",
                    description="",
                ))
        
        # Tier 2: Category defaults (if weak authoritativeness)
        if authoritativeness_tier == "weak" and api_category_hint:
            category_defaults = self.fallback_config.get("category_defaults", {}).get(api_category_hint, [])
            for res in category_defaults[:5]:  # Limit to top 5
                candidates.append(ResourceCandidate(
                    name=res["name"],
                    endpoint=res["endpoint"],
                    id_field=res.get("id_field", "id"),
                    source="fallback_tier2_category",
                    confidence=0.6,  # Medium trust
                    method="GET",
                    description="",
                ))
        
        # Tier 3: Generic patterns (prefer empty; fail-closed over hallucination)
        # Intentionally empty by default
        
        return candidates
    
    def _derive_resource_name(self, path: str) -> str:
        """Derive a resource name from an endpoint path"""
        # Normalize path
        path = self._normalize_path(path).strip().lower()
        if path.startswith("/"):
            path = path[1:]
        if path.endswith("/"):
            path = path[:-1]
        
        # Split by /
        segments = [s for s in path.split("/") if s]
        
        # Filter out version segments and common prefixes
        filtered = []
        for seg in segments:
            if re.match(r'^v\d+$', seg):  # v1, v2, etc.
                continue
            if seg in ("api", "rest"):
                continue
            # Skip path params for naming (e.g. "{id}")
            if seg.startswith("{") and seg.endswith("}"):
                continue
            filtered.append(seg)
        
        if not filtered:
            return "resource"

        # Prefer a stable "entity" name over action-like suffixes.
        # Examples:
        # - /persons/getAll -> persons
        # - /deals/getSummary -> deals
        # - /organizations/search -> organizations
        last = filtered[-1]
        if self._is_action_segment(last) and len(filtered) >= 2:
            name = filtered[-2]
        else:
            name = last
        
        # Clean up
        name = re.sub(r'[^a-z0-9_]', '_', name)
        name = name.strip('_')
        
        return name or "resource"

    def _is_action_segment(self, seg: str) -> bool:
        """Heuristic: determine if a path segment is an action/verb rather than an entity."""
        s = (seg or "").strip().lower()
        if not s:
            return False
        if s in self._ACTION_SUFFIXES:
            return True
        # Treat things like "getsummary", "getall", "searchxyz" as action-like
        return bool(self._ACTION_PREFIX_RE.match(s))

    def _normalize_collection_path(self, norm_path: str) -> str:
        """
        Normalize a path to its likely collection root:
          - `/persons/getAll`  -> `/persons`      (action suffix)
          - `/pet/{petId}`     -> `/pet`          (trailing item id)
          - `/store/order/{id}`-> `/store/order`  (trailing item id)
        Without the `{id}` collapse, OpenAPI specs that lack a bare collection
        GET (Petstore3 has no `GET /pet`, only `GET /pet/{petId}` and
        `GET /pet/findByTags`) leave the path classifier with only action-tail
        candidates — the connector then has no real resource to list.
        """
        p = self._normalize_path(norm_path)
        if not p or p == "/":
            return p
        segs = [s for s in p.split("/") if s]
        if len(segs) < 2:
            return p
        last_raw = segs[-1].strip()
        last_lower = last_raw.lower()
        # Drop trailing {param} segment first; what remains may also end in an action suffix.
        if last_raw.startswith("{") and last_raw.endswith("}"):
            segs = segs[:-1]
            if not segs:
                return p
            # Re-examine the new tail for an action suffix in the same pass.
            last_raw = segs[-1].strip()
            last_lower = last_raw.lower()
        if self._is_action_segment(last_lower):
            new_segs = segs[:-1]
            if new_segs:
                segs = new_segs
        return "/" + "/".join(segs) if segs else p
    
    def _rank_candidates(self, candidates: List[ResourceCandidate]) -> List[ResourceCandidate]:
        """
        Rank candidates by quality.
        
        Prioritizes:
        1. Higher confidence
        2. Context7 structured over doc_text over fallback
        3. Shorter paths (simpler)
        """
        source_priority = {
            "context7_structured": 3,
            "doc_text": 2,
            "fallback_tier1_api_specific": 2,
            "fallback_tier2_category": 1,
            "fallback_tier3_generic": 0,
        }
        
        def rank_key(c: ResourceCandidate) -> Tuple[float, int, int]:
            priority = source_priority.get(c.source, 0)
            path_length = len(c.endpoint)
            return (c.confidence, priority, -path_length)  # Higher confidence, higher priority, shorter path
        
        return sorted(candidates, key=rank_key, reverse=True)

