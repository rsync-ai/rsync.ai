"""
HTML Content Extractor with Quality Scoring

Provides semantic HTML extraction for API documentation with:
- Main content extraction (Readability-style)
- Boilerplate removal
- Code block preservation
- Quality scoring for documentation relevance

VERSION: 1.0.0
"""

import re
import os
import logging
from typing import Dict, Any, Optional, List, Tuple
from dataclasses import dataclass, field
from html.parser import HTMLParser
from html import unescape

import yaml

logger = logging.getLogger(__name__)


@dataclass
class ExtractionResult:
    """Result from HTML extraction"""
    success: bool
    text: str = ""
    text_length: int = 0
    code_blocks: List[str] = field(default_factory=list)
    links: List[str] = field(default_factory=list)
    headers: List[str] = field(default_factory=list)
    quality_score: float = 0.0
    quality_details: Dict[str, float] = field(default_factory=dict)
    error: Optional[str] = None
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "text_length": self.text_length,
            "code_blocks_count": len(self.code_blocks),
            "links_count": len(self.links),
            "headers_count": len(self.headers),
            "quality_score": self.quality_score,
            "quality_details": self.quality_details,
            "error": self.error,
        }


class ContentExtractor(HTMLParser):
    """
    HTML parser that extracts main content while removing boilerplate.
    
    Features:
    - Preserves code blocks
    - Removes navigation, footers, ads
    - Extracts headers for structure
    - Tracks links for density calculation
    """
    
    # Tags to skip entirely (including content)
    SKIP_TAGS = {
        'script', 'style', 'noscript', 'iframe', 'svg', 'canvas',
        'head', 'meta', 'link', 'template', 'slot'
    }
    
    # Tags that typically contain navigation/boilerplate
    BOILERPLATE_TAGS = {'nav', 'footer', 'aside', 'header'}
    
    # Classes/IDs that indicate boilerplate
    BOILERPLATE_PATTERNS = [
        r'nav', r'menu', r'sidebar', r'footer', r'header',
        r'cookie', r'banner', r'ad[-_]?', r'social', r'share',
        r'comment', r'related', r'recommend', r'subscribe',
        r'newsletter', r'popup', r'modal', r'overlay'
    ]
    
    # Tags that preserve whitespace/formatting
    PRE_TAGS = {'pre', 'code', 'textarea'}
    
    # Block-level tags (add newlines)
    BLOCK_TAGS = {
        'div', 'p', 'br', 'hr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'li', 'ul', 'ol', 'table', 'tr', 'td', 'th', 'blockquote',
        'section', 'article', 'main', 'aside', 'figure', 'figcaption'
    }
    
    def __init__(self):
        super().__init__()
        self.reset_state()
        
    def reset_state(self):
        """Reset parser state for new document"""
        self.text_parts: List[str] = []
        self.code_blocks: List[str] = []
        self.links: List[str] = []
        self.headers: List[str] = []
        
        self._skip_depth = 0
        self._boilerplate_depth = 0
        self._pre_depth = 0
        self._current_code = []
        self._current_header = []
        self._in_header = False
        self._header_tag = None
        
    def _is_boilerplate_element(self, tag: str, attrs: List[Tuple[str, str]]) -> bool:
        """Check if element is likely boilerplate based on tag/attrs"""
        if tag in self.BOILERPLATE_TAGS:
            return True
            
        # Check class and id attributes
        for attr_name, attr_value in attrs:
            if attr_name in ('class', 'id') and attr_value:
                attr_lower = attr_value.lower()
                for pattern in self.BOILERPLATE_PATTERNS:
                    if re.search(pattern, attr_lower):
                        return True
        return False
    
    def handle_starttag(self, tag: str, attrs: List[Tuple[str, str]]):
        tag = tag.lower()
        
        # Track skip tags
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
            
        if self._skip_depth > 0:
            return
            
        # Track boilerplate sections
        if self._is_boilerplate_element(tag, attrs):
            self._boilerplate_depth += 1
            return
            
        if self._boilerplate_depth > 0:
            return
            
        # Track pre/code blocks
        if tag in self.PRE_TAGS:
            self._pre_depth += 1
            if tag == 'code' or tag == 'pre':
                self._current_code = []
            return
            
        # Track headers
        if tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self._in_header = True
            self._header_tag = tag
            self._current_header = []
            
        # Track links
        if tag == 'a':
            for attr_name, attr_value in attrs:
                if attr_name == 'href' and attr_value:
                    self.links.append(attr_value)
                    
        # Add newlines for block elements
        if tag in self.BLOCK_TAGS:
            self.text_parts.append('\n')
            
    def handle_endtag(self, tag: str):
        tag = tag.lower()
        
        # Track skip tags
        if tag in self.SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
            
        if self._skip_depth > 0:
            return
            
        # Track boilerplate
        if tag in self.BOILERPLATE_TAGS or self._boilerplate_depth > 0:
            if tag in self.BOILERPLATE_TAGS:
                self._boilerplate_depth = max(0, self._boilerplate_depth - 1)
            return
            
        # Track pre/code blocks
        if tag in self.PRE_TAGS:
            self._pre_depth = max(0, self._pre_depth - 1)
            if (tag == 'code' or tag == 'pre') and self._current_code:
                code_text = ''.join(self._current_code)
                if code_text.strip():
                    self.code_blocks.append(code_text)
                    self.text_parts.append(f'\n```\n{code_text}\n```\n')
                self._current_code = []
            return
            
        # Track headers
        if tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            if self._in_header and self._current_header:
                header_text = ''.join(self._current_header).strip()
                if header_text:
                    self.headers.append(header_text)
            self._in_header = False
            self._header_tag = None
            self._current_header = []
            
        # Add newlines for block elements
        if tag in self.BLOCK_TAGS:
            self.text_parts.append('\n')
            
    def handle_data(self, data: str):
        if self._skip_depth > 0 or self._boilerplate_depth > 0:
            return
            
        # Collect code block content
        if self._pre_depth > 0:
            self._current_code.append(data)
            return
            
        # Collect header content
        if self._in_header:
            self._current_header.append(data)
            
        # Add to main text
        self.text_parts.append(data)
        
    def handle_entityref(self, name: str):
        if self._skip_depth > 0 or self._boilerplate_depth > 0:
            return
        char = unescape(f'&{name};')
        if self._pre_depth > 0:
            self._current_code.append(char)
        else:
            self.text_parts.append(char)
            if self._in_header:
                self._current_header.append(char)
                
    def handle_charref(self, name: str):
        if self._skip_depth > 0 or self._boilerplate_depth > 0:
            return
        char = unescape(f'&#{name};')
        if self._pre_depth > 0:
            self._current_code.append(char)
        else:
            self.text_parts.append(char)
            if self._in_header:
                self._current_header.append(char)
    
    def get_text(self) -> str:
        """Get extracted text with normalized whitespace"""
        text = ''.join(self.text_parts)
        # Normalize whitespace
        text = re.sub(r'[ \t]+', ' ', text)
        text = re.sub(r'\n\s*\n\s*\n+', '\n\n', text)
        return text.strip()


def extract_content(html: str, max_length: int = 500000) -> ExtractionResult:
    """
    Extract main content from HTML.
    
    Args:
        html: Raw HTML string
        max_length: Maximum output length
        
    Returns:
        ExtractionResult with extracted content
    """
    if not html or not html.strip():
        return ExtractionResult(
            success=False,
            error="Empty HTML input"
        )
    
    try:
        parser = ContentExtractor()
        parser.feed(html)
        
        text = parser.get_text()
        
        # Truncate if needed
        if len(text) > max_length:
            text = text[:max_length] + "\n\n[Content truncated...]"
        
        return ExtractionResult(
            success=True,
            text=text,
            text_length=len(text),
            code_blocks=parser.code_blocks,
            links=parser.links,
            headers=parser.headers,
        )
        
    except Exception as e:
        logger.warning(f"HTML extraction failed: {e}")
        return ExtractionResult(
            success=False,
            error=f"Extraction failed: {e}"
        )


# Quality scoring configuration cache
_quality_config: Optional[Dict[str, Any]] = None


def _load_quality_config() -> Dict[str, Any]:
    """Load quality scoring configuration"""
    global _quality_config
    
    if _quality_config is not None:
        return _quality_config
    
    # Default config
    config = {
        "min_score": 0.5,
        "weights": {
            "text_length": 0.15,
            "auth_hints": 0.25,
            "endpoint_evidence": 0.25,
            "link_density": 0.10,
            "boilerplate": 0.10,
            "code_blocks": 0.15,
        },
        "text_length": {
            "min_chars": 500,
            "optimal_chars": 5000,
            "max_chars": 500000,
        },
        "auth_hints": [
            "authorization", "authentication", "api key", "api_key",
            "bearer", "oauth", "token", "credentials", "x-api-key",
        ],
        "endpoint_evidence": [
            "GET /", "POST /", "PUT /", "DELETE /", "PATCH /",
            "curl ", "HTTP/1", "HTTP/2", "-X GET", "-X POST",
        ],
        "max_link_density": 0.3,
        "boilerplate_patterns": [
            "sign up", "log in", "cookie policy", "privacy policy",
            "terms of service", "all rights reserved", "subscribe to newsletter",
        ],
    }
    
    # Try to load from config file
    try:
        config_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "config",
            "docs_fetch_rules.yaml"
        )
        if os.path.exists(config_path):
            with open(config_path, 'r') as f:
                yaml_config = yaml.safe_load(f) or {}
            quality_config = yaml_config.get("quality", {})
            
            # Merge with defaults
            if quality_config:
                config["min_score"] = quality_config.get("min_score", config["min_score"])
                config["weights"] = quality_config.get("weights", config["weights"])
                config["text_length"] = quality_config.get("text_length", config["text_length"])
                config["auth_hints"] = quality_config.get("auth_hints", config["auth_hints"])
                config["endpoint_evidence"] = quality_config.get("endpoint_evidence", config["endpoint_evidence"])
                config["max_link_density"] = quality_config.get("max_link_density", config["max_link_density"])
                config["boilerplate_patterns"] = quality_config.get("boilerplate_patterns", config["boilerplate_patterns"])
    except Exception as e:
        logger.debug(f"Using default quality config: {e}")
    
    _quality_config = config
    return config


def score_documentation_quality(extraction: ExtractionResult) -> ExtractionResult:
    """
    Score the quality of extracted documentation.
    
    Evaluates:
    - Text length (optimal range)
    - Auth hint presence
    - Endpoint evidence
    - Link density (lower is better)
    - Boilerplate presence (lower is better)
    - Code block presence
    
    Args:
        extraction: ExtractionResult from extract_content
        
    Returns:
        ExtractionResult with quality_score and quality_details populated
    """
    if not extraction.success:
        extraction.quality_score = 0.0
        return extraction
    
    config = _load_quality_config()
    weights = config["weights"]
    text = extraction.text.lower()
    
    scores = {}
    
    # 1. Text length score
    text_config = config["text_length"]
    min_chars = text_config["min_chars"]
    optimal_chars = text_config["optimal_chars"]
    max_chars = text_config["max_chars"]
    
    if extraction.text_length < min_chars:
        scores["text_length"] = extraction.text_length / min_chars * 0.5
    elif extraction.text_length <= optimal_chars:
        scores["text_length"] = 0.5 + (extraction.text_length - min_chars) / (optimal_chars - min_chars) * 0.5
    elif extraction.text_length <= max_chars:
        # Slight penalty for very long docs
        scores["text_length"] = 1.0 - (extraction.text_length - optimal_chars) / (max_chars - optimal_chars) * 0.2
    else:
        scores["text_length"] = 0.7  # Truncated but still usable
    
    # 2. Auth hints score
    auth_hints = config["auth_hints"]
    auth_matches = sum(1 for hint in auth_hints if hint in text)
    scores["auth_hints"] = min(1.0, auth_matches / 3)  # 3+ hints = full score
    
    # 3. Endpoint evidence score
    endpoint_evidence = config["endpoint_evidence"]
    endpoint_matches = sum(1 for pattern in endpoint_evidence if pattern.lower() in text)
    scores["endpoint_evidence"] = min(1.0, endpoint_matches / 3)  # 3+ matches = full score
    
    # 4. Link density score (lower density = higher score)
    word_count = len(text.split())
    link_count = len(extraction.links)
    if word_count > 0:
        link_density = link_count / word_count
        max_density = config["max_link_density"]
        if link_density <= max_density:
            scores["link_density"] = 1.0 - (link_density / max_density) * 0.5
        else:
            scores["link_density"] = 0.5 * max(0, 1 - (link_density - max_density) / max_density)
    else:
        scores["link_density"] = 0.5
    
    # 5. Boilerplate score (less boilerplate = higher score)
    boilerplate_patterns = config["boilerplate_patterns"]
    boilerplate_matches = sum(1 for pattern in boilerplate_patterns if pattern in text)
    scores["boilerplate"] = max(0.0, 1.0 - boilerplate_matches * 0.15)
    
    # 6. Code blocks score
    code_block_count = len(extraction.code_blocks)
    if code_block_count == 0:
        scores["code_blocks"] = 0.3  # No code blocks, but not a dealbreaker
    elif code_block_count <= 5:
        scores["code_blocks"] = 0.3 + code_block_count * 0.14
    else:
        scores["code_blocks"] = 1.0
    
    # Calculate weighted average
    total_score = sum(
        scores.get(key, 0) * weight
        for key, weight in weights.items()
    )
    
    extraction.quality_score = round(total_score, 3)
    extraction.quality_details = {k: round(v, 3) for k, v in scores.items()}
    
    return extraction


def extract_and_score(html: str, max_length: int = 500000) -> ExtractionResult:
    """
    Extract content from HTML and score quality in one call.
    
    Args:
        html: Raw HTML string
        max_length: Maximum output length
        
    Returns:
        ExtractionResult with content and quality score
    """
    result = extract_content(html, max_length)
    if result.success:
        result = score_documentation_quality(result)
    return result


def meets_quality_threshold(
    extraction: ExtractionResult,
    min_score: Optional[float] = None
) -> bool:
    """
    Check if extraction meets minimum quality threshold.
    
    Args:
        extraction: Extraction result to check
        min_score: Override minimum score (uses config default if None)
        
    Returns:
        True if quality meets threshold
    """
    if not extraction.success:
        return False
    
    if min_score is None:
        config = _load_quality_config()
        min_score = config["min_score"]
    
    return extraction.quality_score >= min_score
