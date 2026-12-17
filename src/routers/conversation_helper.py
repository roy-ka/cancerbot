import asyncio
import hashlib
import html as _html
import ipaddress
import os
import random
import re
import socket
import time
import xml.etree.ElementTree as ET
from defusedxml.ElementTree import fromstring as _safe_fromstring
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import quote_plus, urlparse
import httpx
import logging
import wikipediaapi
from bs4 import BeautifulSoup
from src.classes.ollama_connector import OllamaConnector

logger = logging.getLogger(__name__)
from src.retrieval.db_connector import dbConnector
from src.retrieval import local_first_enabled, retrieve_if_sufficient
from src.xml_to_source import pubmed_article_xml_to_source
from src.utils.timing import timed_stage

_RETRY_MAX = 2
_RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504})
MIN_FULLTEXT_WORDS = 20

# Chunks embedded per Ollama request. Batching turns one round trip per chunk
# into one per batch; the cap keeps a single request's payload bounded when a
# message pulls in many long sources at once.
_EMBED_BATCH_SIZE = 32

# Publication-type → evidence level, roughly following the evidence pyramid.
# Keys are lowercased PubMed PublicationType values (and a few CrossRef `type`
# values); a source's level is the highest match across all its types.
EVIDENCE_LEVELS: dict[str, int] = {
    # 5 — synthesized evidence
    "meta-analysis": 5,
    "systematic review": 5,
    # 4 — randomized primary evidence
    "randomized controlled trial": 4,
    "controlled clinical trial": 4,
    # 3 — other trials / comparative studies
    "clinical trial": 3,
    "clinical trial, phase i": 3,
    "clinical trial, phase ii": 3,
    "clinical trial, phase iii": 3,
    "clinical trial, phase iv": 3,
    "multicenter study": 3,
    "observational study": 3,
    "comparative study": 3,
    "cohort studies": 3,
    # 2 — narrative reviews and ordinary research articles
    "review": 2,
    "journal article": 2,
    "journal-article": 2,  # CrossRef
    # 1 — weak / anecdotal
    "case reports": 1,
    "letter": 1,
    "historical article": 1,
    "posted-content": 1,  # CrossRef preprints
    # 0 — non-evidence (also hard-excluded from retrieval, see EXCLUDED_PUB_TYPES)
    "editorial": 0,
    "comment": 0,
    "published erratum": 0,
    "retracted publication": 0,
    "retraction of publication": 0,
}

_DEFAULT_EVIDENCE_LEVEL = 2

# Publication types excluded from retrieval outright rather than down-ranked.
# Applied as a `must_not` in src/retrieval/search.py so that sources with no
# pub_types at all (Wikipedia, URL fetches, everything indexed before this
# field existed) are unaffected.
EXCLUDED_PUB_TYPES: frozenset[str] = frozenset({
    "editorial",
    "comment",
    "published erratum",
    "retracted publication",
    "retraction of publication",
})


def _derive_evidence_level(pub_types: list[str] | None) -> int:
    """Highest evidence level across a source's publication types.

    Unknown/absent types fall back to _DEFAULT_EVIDENCE_LEVEL so an unrecognised
    type never scores a source *below* an ordinary article — only explicitly
    weak types (case reports, editorials) sink it.
    """
    if not pub_types:
        return _DEFAULT_EVIDENCE_LEVEL
    levels = [EVIDENCE_LEVELS[t.strip().lower()] for t in pub_types if t and t.strip().lower() in EVIDENCE_LEVELS]
    return max(levels) if levels else _DEFAULT_EVIDENCE_LEVEL


def _normalise_pub_types(pub_types: list[str] | None) -> list[str]:
    """Lowercase + dedupe publication types for exact-match keyword querying."""
    if not pub_types:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for t in pub_types:
        key = (t or "").strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _coerce_pub_year(value: Any) -> int | None:
    """Parse a publication year into an int, or None if it isn't a sane year."""
    try:
        year = int(str(value).strip()[:4])
    except (TypeError, ValueError):
        return None
    return year if 1500 <= year <= 2200 else None


async def _retry_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    retries: int = _RETRY_MAX,
    **kwargs,
) -> httpx.Response:
    """GET with exponential backoff on transient HTTP errors and network failures."""
    delay = 1.0
    last_exc: Exception | None = None
    resp: httpx.Response | None = None
    for attempt in range(retries):
        try:
            resp = await client.get(url, **kwargs)
            if resp.status_code in _RETRYABLE_HTTP and attempt < retries - 1:
                logger.warning("[http] %s status=%d, retry %d/%d", url[:80], resp.status_code, attempt + 1, retries)
                await asyncio.sleep(delay + random.uniform(0, 0.5))
                delay *= 2
                continue
            return resp
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ConnectError) as exc:
            last_exc = exc
            if attempt < retries - 1:
                logger.warning("[http] %s %s, retry %d/%d", url[:80], exc, attempt + 1, retries)
                await asyncio.sleep(delay + random.uniform(0, 0.5))
                delay *= 2
    if last_exc:
        raise last_exc
    return resp  # type: ignore[return-value]

StageEmitter = Callable[[str, Dict[str, Any]], Awaitable[None]]


def _chunk_text(text: str, max_words: int = 150, overlap: int = 40) -> list[str]:
    """Split text into overlapping word-window chunks."""
    words = text.split()
    if len(words) <= max_words:
        return [text]
    chunks = []
    step = max_words - overlap
    for start in range(0, len(words), step):
        chunk = " ".join(words[start : start + max_words])
        chunks.append(chunk)
        if start + max_words >= len(words):
            break
    return chunks

_URL_RE = re.compile(r'https?://\S+', re.IGNORECASE)

_PRIVATE_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),   # CGNAT / cloud-internal
    ipaddress.ip_network("192.0.0.0/24"),    # IETF protocol assignments
    ipaddress.ip_network("192.0.2.0/24"),    # TEST-NET-1
    ipaddress.ip_network("198.18.0.0/15"),   # benchmarking
    ipaddress.ip_network("240.0.0.0/4"),     # reserved
    ipaddress.ip_network("224.0.0.0/4"),     # multicast
    ipaddress.ip_network("255.255.255.255/32"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fc00::/7"),        # unique local
    ipaddress.ip_network("fe80::/10"),       # link local
    ipaddress.ip_network("ff00::/8"),        # multicast
    ipaddress.ip_network("64:ff9b::/96"),    # IPv4/IPv6 translation
]
_BLOCKED_HOSTS = frozenset({"localhost", "localhost."})
_MAX_MESSAGE_URLS = 3

# Caps on anything fetched from a URL we do not control.
_MAX_FETCH_BYTES = 5 * 1024 * 1024   # abort a response body past this size
_MAX_REDIRECTS = 3                   # hops followed manually, each re-validated


def _is_blocked_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True if an IP belongs to a range that must never be fetched."""
    if any(addr in net for net in _PRIVATE_NETS):
        return True
    # Catch-alls for ranges not enumerated above (and IPv4-mapped IPv6 forms)
    if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
        return True
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None and _is_blocked_address(mapped):
        return True
    return False


def _is_safe_url(url: str) -> bool:
    """Cheap synchronous pre-filter: http/https, and not a literal private IP.

    This cannot be trusted on its own — a hostname that *resolves* to a private
    address passes here, because resolving would block the event loop. Callers
    that actually perform a request must use `_validate_fetch_target`, which
    resolves the name and checks every address it maps to.
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host or host in _BLOCKED_HOSTS:
            return False
        try:
            return not _is_blocked_address(ipaddress.ip_address(host))
        except ValueError:
            return True
    except Exception:
        return False


def _resolve_host(host: str, port: int) -> list[str]:
    """Every address `host` resolves to. Blocking — call via asyncio.to_thread."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return []
    return [info[4][0] for info in infos]


async def _validate_fetch_target(url: str) -> bool:
    """True only if `url` is http/https and resolves exclusively to public addresses.

    This is the gate that must guard every outbound fetch of a URL derived from
    user input or third-party data. `_is_safe_url` alone is not sufficient: it
    only rejects *literal* private IPs, so `http://internal-service:8100/`,
    `http://metadata.google.internal/` and public DNS names that answer with
    127.0.0.1 all sail past it and reach internal services.

    Known limitation: the address is validated before the request, and httpx
    resolves the name again when it connects, leaving a narrow DNS-rebinding
    window. Closing it entirely requires pinning the socket to the validated
    address, which conflicts with TLS hostname verification — so this checks
    every resolved address and re-checks each redirect hop instead.
    """
    if not _is_safe_url(url):
        logger.warning("[ssrf] blocked non-public URL: %s", url[:120])
        return False

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    try:
        ipaddress.ip_address(host)
        return True  # literal IP already vetted by _is_safe_url
    except ValueError:
        pass

    addresses = await asyncio.to_thread(_resolve_host, host, port)
    if not addresses:
        logger.warning("[ssrf] blocked unresolvable host: %s", host[:120])
        return False

    for raw in addresses:
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            logger.warning("[ssrf] blocked unparseable address %r for host %s", raw, host[:80])
            return False
        if _is_blocked_address(addr):
            logger.warning("[ssrf] blocked host %s resolving to non-public %s", host[:80], raw)
            return False
    return True


async def _safe_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int = _MAX_FETCH_BYTES,
    **kwargs,
) -> httpx.Response | None:
    """GET a URL, validating the target and every redirect hop, capped at max_bytes.

    Returns None when the target is not fetchable (blocked, too large, too many
    redirects, or a transport error). Redirects are followed manually because
    httpx's `follow_redirects=True` would chase a hop into the private range
    without ever consulting the validator.
    """
    kwargs.pop("follow_redirects", None)
    current = url

    for _ in range(_MAX_REDIRECTS + 1):
        if not await _validate_fetch_target(current):
            return None
        try:
            async with client.stream("GET", current, follow_redirects=False, **kwargs) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        return None
                    current = str(resp.url.join(location))
                    continue

                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    logger.warning("[fetch] %s declares %s bytes, over the %d cap", current[:80], declared, max_bytes)
                    return None

                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        logger.warning("[fetch] %s exceeded the %d byte cap, aborting", current[:80], max_bytes)
                        return None
                # Re-attach the fully read body so callers can use .content/.text
                resp._content = bytes(body)
                return resp
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ConnectError, httpx.HTTPError) as exc:
            logger.warning("[fetch] %s failed: %s: %s", current[:80], type(exc).__name__, exc)
            return None

    logger.warning("[fetch] too many redirects starting at %s", url[:80])
    return None


_SPAM_RE = re.compile(
    r'(?i)(\bxxx\b|sex\s*(?:tape|video|videos?)\b|'
    r'\bporn\b|\bnude\b|\bnaked\b|webcam\s*(?:sex|live)|'
    r'adult\s*content|explicit\s*(?:content|material)|'
    r'\bsexvideo\b|\bsextape\b)',
)


def _filter_url_terms(terms: list[str]) -> list[str]:
    """Remove URL-shaped strings from a term list so they are not sent to PubMed/CrossRef."""
    return [t for t in terms if not _URL_RE.match(t.strip())]


def _extract_urls_from_texts(texts: list[str]) -> list[str]:
    """Return unique, safe URLs found across a list of message texts (max _MAX_MESSAGE_URLS)."""
    seen: set[str] = set()
    out: list[str] = []
    for text in texts:
        for url in _URL_RE.findall(text):
            url = url.rstrip('.,;:!?)')
            if url not in seen and _is_safe_url(url):
                seen.add(url)
                out.append(url)
                if len(out) >= _MAX_MESSAGE_URLS:
                    return out
    return out


def _url_fetch_to_source(result: dict) -> dict:
    """Convert a fetch_url_contents result to the shape expected by _embed_and_index_sources."""
    return {
        "source_type": "url",
        "pmid": None,
        "doi": None,
        "title": result.get("title"),
        "content_for_embedding": result.get("content_for_embedding"),
        "tags": ["url", "external"],
        "abstract_source": "url",
        "url": result.get("url"),
    }


# Stop words that must never be used as search terms even if NLP mis-tags them.
# Mirrors STOP_ENTS in nlp_service/extraction.py plus the fallback extraction stop list.
_TERM_STOP_WORDS: frozenset[str] = frozenset({
    # Common English function words / fallback stop list
    'the', 'and', 'or', 'is', 'are', 'was', 'were', 'be', 'been',
    'what', 'that', 'this', 'from', 'with', 'for', 'but', 'not',
    'has', 'have', 'had', 'can', 'could', 'will', 'would', 'should',
    'may', 'might', 'do', 'does', 'did', 'get', 'got', 'use', 'used',
    'how', 'why', 'when', 'where', 'who', 'which', 'there', 'here',
    'also', 'just', 'very', 'more', 'most', 'such', 'than', 'then',
    'about', 'like', 'into', 'over', 'after', 'some', 'any', 'all',
    # Request / imperative verbs (NLP STOP_ENTS)
    'tell', 'give', 'show', 'explain', 'describe', 'list', 'find',
    'know', 'need', 'want', 'help', 'make', 'look', 'take',
    'see', 'say', 'let', 'put', 'ask',
    # Other frequent false positives
    'no', 'yes', 'not', 'also', 'just',
})


async def _emit_noop(stage: str, data: Dict[str, Any] | None = None) -> None:
    return


def _dedupe_terms(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        term = " ".join((item or "").split()).strip()
        key = term.lower()
        if not term or key in seen:
            continue
        seen.add(key)
        out.append(term)
    return out


def _clean_crossref_text(raw: Optional[str]) -> Optional[str]:
    """Parse CrossRef's JATS/HTML-tagged title or abstract into clean, readable text.

    CrossRef abstracts are wrapped in JATS tags, e.g.
    "<jats:title>Abstract</jats:title><jats:p>...</jats:p>". A blunt tag-strip
    leaves the redundant "Abstract" label as a literal prefix in the output, so
    this drops <jats:title>/<title> elements whose text is just that generic
    label while keeping meaningful structured-abstract headers (Background,
    Methods, Results, ...). Titles carry simpler inline markup (e.g. "<i>gene</i>"
    for italicized gene names), which falls through to the blunt-strip fallback.
    """
    if not raw:
        return None
    try:
        soup = BeautifulSoup(raw, "html.parser")
        parts: list[str] = []
        for el in soup.find_all(["jats:title", "title", "jats:p", "p"]):
            text = el.get_text(" ", strip=True)
            if not text:
                continue
            if el.name in ("jats:title", "title") and text.lower() == "abstract":
                continue
            parts.append(text)
        cleaned = " ".join(" ".join(parts).split()).strip()
        if cleaned:
            return cleaned
    except Exception:
        pass
    # Fallback: blunt tag strip (handles malformed/unexpected markup)
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned or None


def _stable_source_id(source: dict) -> str:
    pmid = (source.get("pmid") or "").strip()
    doi = (source.get("doi") or "").strip().lower()
    nct = (source.get("nct") or "").strip()
    url = (source.get("url") or "").strip()
    if pmid:
        return f"pmid:{pmid}"
    if doi:
        return f"doi:{doi}"
    if nct:
        return f"nct:{nct}"
    if url:
        return "url:" + hashlib.sha1(url.encode("utf-8")).hexdigest()
    title = (source.get("title") or "").strip()
    content = (source.get("content_for_embedding") or "").strip()
    return "src:" + hashlib.sha1(f"{title}\n{content}".encode("utf-8")).hexdigest()


async def _correct_spelling_for_extraction(text: str) -> str:
    from src.nlp import correct_spelling
    try:
        corrected = await correct_spelling(text or "")
        if corrected != text:
            logger.info("[conversation_helper] spelling corrected: %r -> %r", text, corrected)
        return corrected
    except Exception as e:
        logger.error(f"[nlp] correct_spelling failed: {type(e).__name__}: {e}")
        return text or ""


async def _extract_terms_from_message(text: str) -> list[str]:
    from src.nlp import extract_terms
    logger.info("[conversation_helper] _extract_terms_from_message input: %r", (text or "")[:200])
    try:
        corrected = await _correct_spelling_for_extraction(text)
        result = await extract_terms(corrected)
        logger.info("[conversation_helper] _extract_terms_from_message output: %s", result)
        return result
    except Exception as e:
        logger.error(f"[nlp] extract_terms failed: {type(e).__name__}: {e}")
        return []


async def _extract_term_groups_from_message(text: str) -> tuple[list[str], list[dict]]:
    from src.nlp import extract_with_groups
    logger.info("[conversation_helper] _extract_term_groups_from_message input: %r", (text or "")[:200])
    try:
        corrected = await _correct_spelling_for_extraction(text)
        terms, groups = await extract_with_groups(corrected)
        logger.info("[conversation_helper] _extract_term_groups_from_message output: terms=%s groups=%s", terms, groups)
        return terms, groups
    except Exception as e:
        logger.error(f"[nlp] extract_with_groups failed: {type(e).__name__}: {e}")
        return [], []


def _search_terms_provider() -> str:
    """'llm' (default) uses the LLM to generate semantic medical search terms;
    'nlp' uses the scispaCy entity extraction + MeSH synonym service. Any
    unrecognised value falls back to 'llm'."""
    value = os.getenv("SEARCH_TERMS_PROVIDER", "llm").strip().lower()
    return value if value in ("llm", "nlp") else "llm"


async def _generate_search_term_groups(text: str) -> tuple[list[str], list[dict]]:
    """LLM-generate (terms, entity_groups) for one question, replacing the NLP
    extraction. Returns the same shape as _extract_term_groups_from_message.

    On an empty result (LLM failure or a question with no medical concepts),
    falls back to NLP extraction so retrieval is never left blind. The LLM is
    robust to typos, so spelling correction is skipped on this path."""
    logger.info("[conversation_helper] _generate_search_term_groups input: %r", (text or "")[:200])
    try:
        result = await OllamaConnector.generate_search_terms(text or "")
        terms = result.get("terms") or []
        groups = result.get("entity_groups") or []
    except Exception as e:
        logger.error(f"[search_terms] generate_search_terms failed: {type(e).__name__}: {e}")
        terms, groups = [], []
    if terms:
        logger.info("[conversation_helper] _generate_search_term_groups output: terms=%s groups=%s", terms, groups)
        return terms, groups
    logger.info("[conversation_helper] LLM produced no terms, falling back to NLP extraction")
    return await _extract_term_groups_from_message(text)


def _merge_entity_groups(groups_per_message: list[list[dict]]) -> list[dict]:
    """Merge entity groups from multiple messages, deduping by term (case-insensitive)."""
    merged: dict[str, dict] = {}
    for groups in groups_per_message:
        for g in groups:
            term = (g.get("term") or "").strip()
            if not term:
                continue
            key = term.lower()
            category = (g.get("category") or "").strip()
            if key not in merged:
                entry = {"term": term, "synonyms": list(g.get("synonyms") or []), "category": category}
                # Only the LLM path sets `kind`; omitting it for NLP groups
                # keeps _build_boolean_term_query's "condition" default.
                if g.get("kind"):
                    entry["kind"] = g["kind"]
                merged[key] = entry
            else:
                existing_syn = {s.lower() for s in merged[key]["synonyms"]}
                for s in g.get("synonyms") or []:
                    if s.lower() not in existing_syn:
                        merged[key]["synonyms"].append(s)
                        existing_syn.add(s.lower())
                # Keep category through the merge (it drives disease_areas and
                # the boolean query's category OR term); fill an empty one if a
                # later group for the same term supplies it.
                if category and not merged[key].get("category"):
                    merged[key]["category"] = category
    return list(merged.values())


def _representative_terms(entity_groups: list[dict], fallback_terms: list[str]) -> list[str]:
    """One term per distinct entity (its own name, not its synonyms).

    Used for search APIs that rank by free-text relevance rather than boolean
    logic (CrossRef, Wikipedia) — feeding them the fully expanded synonym list
    lets a heavily-synonymed entity (e.g. 5 GBM synonyms) dominate the query
    and drown out a single-term entity (e.g. one drug name) in ranking.
    """
    if not entity_groups:
        return fallback_terms
    return [g["term"] for g in entity_groups if g.get("term")]


def _build_boolean_term_query(
    terms: list[str],
    entity_groups: list[dict] | None = None,
    max_terms: int = 12,
    max_groups: int = 6,
) -> tuple[str | None, str]:
    """Build (and_query, flat_query) from extracted terms.

    flat_query is a plain OR of all terms. and_query — only when we know which
    terms belong to which distinct entity (>= 2 groups) — requires at least one
    synonym from each group to co-occur: ``(a OR b) AND (c OR d)``. Otherwise a
    heavily-synonymed entity's OR-matches swamp the results and documents
    combining both entities never surface. Both PubMed's `term` and
    ClinicalTrials.gov's `query.term` accept this boolean syntax.
    """
    flat_query = " OR ".join(f"({t})" for t in terms[:max_terms])

    and_query = None
    if entity_groups and len(entity_groups) >= 2:
        clauses = []
        for g in entity_groups[:max_groups]:
            group_terms = [g["term"], *g.get("synonyms", [])]
            category = g.get("category")
            # The category widens a *disease* group (GBM also matching "brain
            # cancer"). It must not widen a drug/biomarker/procedure group: its
            # category is the cancer area the concept is being asked about, so
            # folding it in as an alternative would let a paper satisfy that
            # clause without mentioning the drug at all — which collapses the
            # AND-of-OR-groups query back into the behaviour it exists to fix.
            # NLP groups carry no `kind` and have always been treated as
            # diseases here, so that stays the default.
            if g.get("kind", "condition") != "condition":
                category = None
            if category and category.lower() not in {t.lower() for t in group_terms}:
                group_terms.append(category)
            clause = " OR ".join(f"({t})" for t in group_terms)
            clauses.append(f"({clause})")
        and_query = " AND ".join(clauses)

    return and_query, flat_query


async def _pubmed_esearch(client: httpx.AsyncClient, search_query: str, max_results: int) -> list[str]:
    esearch_url = (
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
        f"?db=pubmed&retmode=json&retmax={max_results}&sort=relevance&term={quote_plus(search_query)}"
    )
    esearch_resp = await _retry_get(client, esearch_url)
    esearch_resp.raise_for_status()
    return (esearch_resp.json().get("esearchresult") or {}).get("idlist") or []


async def _search_pubmed_sources(
    client: httpx.AsyncClient,
    terms: list[str],
    max_results: int = 10,
    entity_groups: list[dict] | None = None,
) -> list[dict]:
    if not terms:
        return []

    and_query, flat_query = _build_boolean_term_query(terms, entity_groups)

    try:
        id_list: list[str] = []
        if and_query:
            id_list = await _pubmed_esearch(client, and_query, max_results)
            if not id_list:
                logger.info("[pubmed] AND-grouped query returned nothing, falling back to flat OR query")
        if not id_list:
            id_list = await _pubmed_esearch(client, flat_query, max_results)
    except Exception as e:
        logger.warning(f"[pubmed] esearch failed: {e}")
        return []

    if not id_list:
        return []

    efetch_url = (
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
        f"?db=pubmed&id={','.join(id_list[:max_results])}&retmode=xml"
    )

    try:
        efetch_resp = await _retry_get(client, efetch_url)
        efetch_resp.raise_for_status()
        root = _safe_fromstring(efetch_resp.text)
    except Exception as e:
        logger.warning(f"[pubmed] efetch failed: {e}")
        return []

    out: list[dict] = []
    for article in root.findall(".//PubmedArticle"):
        try:
            source = pubmed_article_xml_to_source(ET.tostring(article, encoding="unicode"))
        except Exception:
            continue
        if not source.get("content_for_embedding"):
            continue
        source["source_type"] = "pubmed"
        source["abstract_source"] = source.get("abstract_source") or "pubmed"
        out.append(source)
        if len(out) >= max_results:
            break

    logger.info(f"[pubmed] fetched {len(out)} articles")
    return out

_CT_API_URL = "https://clinicaltrials.gov/api/v2/studies"
_CT_FIELDS = ",".join([
    "protocolSection.identificationModule",
    "protocolSection.descriptionModule",
    "protocolSection.conditionsModule",
    "protocolSection.armsInterventionsModule",
    "protocolSection.designModule",
    "protocolSection.statusModule",
    "hasResults",
])


def _clinicaltrial_to_source(study: dict) -> dict | None:
    """Convert one ClinicalTrials.gov v2 study record to a source dict.

    Returns None if the record has no usable NCT id or descriptive text.
    """
    ps = study.get("protocolSection") or {}
    idm = ps.get("identificationModule") or {}
    nct = (idm.get("nctId") or "").strip()
    if not nct:
        return None

    title = (idm.get("briefTitle") or idm.get("officialTitle") or "").strip()
    desc = ps.get("descriptionModule") or {}
    summary = (desc.get("briefSummary") or desc.get("detailedDescription") or "").strip()

    status_mod = ps.get("statusModule") or {}
    status = (status_mod.get("overallStatus") or "").strip()
    conditions = (ps.get("conditionsModule") or {}).get("conditions") or []
    interventions = [
        (i.get("name") or "").strip()
        for i in (ps.get("armsInterventionsModule") or {}).get("interventions") or []
        if (i.get("name") or "").strip()
    ]
    phases = (ps.get("designModule") or {}).get("phases") or []

    # A compact structured context line, then the free-text summary. Both feed
    # the embedding, so the trial is retrievable by its conditions/drugs even
    # when the summary phrases them differently.
    facts = []
    if conditions:
        facts.append(f"Conditions: {', '.join(conditions)}")
    if interventions:
        facts.append(f"Interventions: {', '.join(interventions)}")
    if phases:
        facts.append(f"Phase: {', '.join(phases)}")
    if status:
        facts.append(f"Status: {status}")
    facts_line = " | ".join(facts)

    content_for_embedding = "\n\n".join(p for p in [title, facts_line, summary] if p).strip()
    if not content_for_embedding:
        return None

    # Completion year drives the recency boost (falls back to the start date).
    year = None
    for key in ("completionDateStruct", "primaryCompletionDateStruct", "startDateStruct"):
        year = _coerce_pub_year((status_mod.get(key) or {}).get("date"))
        if year:
            break

    # A completed trial *with posted results* is real evidence → level 3
    # ("clinical trial"). A registration without results shouldn't be inflated,
    # so it's left to the default (2) via an empty pub_types.
    has_results = bool(study.get("hasResults"))
    pub_types = ["clinical trial"] if has_results else None

    return {
        "source_type": "clinicaltrials",
        "nct": nct,
        "pmid": None,
        "doi": None,
        "title": title or nct,
        "content_for_embedding": content_for_embedding,
        "tags": ["clinical_trial"],
        "abstract_source": "clinicaltrials",
        "url": f"https://clinicaltrials.gov/study/{nct}",
        "year": year,
        "pub_types": pub_types,
    }


async def _search_clinicaltrials_sources(
    client: httpx.AsyncClient,
    terms: list[str],
    max_results: int = 3,
    entity_groups: list[dict] | None = None,
) -> list[dict]:
    """Search ClinicalTrials.gov (v2 REST API) for COMPLETED trials matching
    the terms, for grounding answers in trial evidence.

    Only completed trials are indexed — recruiting/active trials are handled
    by the separate opt-in participation feature, not this automatic search.
    """
    if not terms:
        return []

    and_query, flat_query = _build_boolean_term_query(terms, entity_groups)

    async def _query(term_query: str) -> list[dict]:
        params = {
            "query.term": term_query,
            "filter.overallStatus": "COMPLETED",
            "pageSize": max_results,
            "fields": _CT_FIELDS,
            "format": "json",
        }
        resp = await _retry_get(client, _CT_API_URL, params=params)
        resp.raise_for_status()
        return (resp.json() or {}).get("studies") or []

    try:
        studies: list[dict] = []
        if and_query:
            studies = await _query(and_query)
            if not studies:
                logger.info("[clinicaltrials] AND-grouped query returned nothing, falling back to flat OR query")
        if not studies:
            studies = await _query(flat_query)
    except Exception as e:
        logger.warning(f"[clinicaltrials] request failed: {e}")
        return []

    out: list[dict] = []
    for study in studies:
        source = _clinicaltrial_to_source(study)
        if source:
            out.append(source)
        if len(out) >= max_results:
            break

    logger.info(f"[clinicaltrials] fetched {len(out)} trials")
    return out


async def _search_crossref_sources(
    client: httpx.AsyncClient,
    terms: list[str],
    max_results: int = 10,
    entity_groups: list[dict] | None = None,
) -> list[dict]:
    if not terms:
        return []

    # CrossRef's bibliographic search ranks by free-text relevance, not boolean
    # logic — feeding it the fully synonym-expanded term list lets a
    # heavily-synonymed entity dominate the query, so use one representative
    # term per distinct entity when we know the grouping.
    query = " ".join(_representative_terms(entity_groups, terms)[:12])

    url = "https://api.crossref.org/works"
    params = {
        "query.bibliographic": query,
        "rows": max_results,
        "select": "DOI,title,abstract,URL,type,subject,published",
        "filter": "has-abstract:true",
    }
    try:
        resp = await _retry_get(client, url, params=params)
        resp.raise_for_status()
        items = (resp.json().get("message") or {}).get("items") or []
    except Exception as e:
        logger.warning(f"[crossref] request failed: {e}")
        return []

    out: list[dict] = []
    for item in items:
        doi = (item.get("DOI") or "").strip()
        title_arr = item.get("title") or []
        raw_title = (title_arr[0] if isinstance(title_arr, list) and title_arr else "") or ""
        title = _clean_crossref_text(raw_title) or raw_title.strip()
        abstract = _clean_crossref_text(item.get("abstract"))
        if not abstract:
            logger.debug(f"[crossref] skipping doi={doi} — no usable abstract after cleaning")
            continue
        content_for_embedding = f"{title}\n\n{abstract}".strip()
        if _SPAM_RE.search(title):
            logger.warning(f"[crossref] skipping spam/low-quality item doi={doi}: '{title[:80]}'")
            continue
        # CrossRef `published.date-parts` is [[yyyy, mm, dd]] with mm/dd optional
        date_parts = ((item.get("published") or {}).get("date-parts") or [[]])[0]
        pub_year = _coerce_pub_year(date_parts[0]) if date_parts else None

        out.append(
            {
                "source_type": "crossref",
                "pmid": None,
                "doi": doi or None,
                "title": title or None,
                "content_for_embedding": content_for_embedding,
                "tags": ["primary_academic"],
                "abstract_source": "crossref",
                "url": item.get("URL") or (f"https://doi.org/{doi}" if doi else None),
                "year": pub_year,
                "pub_types": [item["type"]] if item.get("type") else None,
                "subjects": item.get("subject") or None,
            }
        )
        if len(out) >= max_results:
            break

    async def _supplement_with_oa_fulltext(entry: dict) -> None:
        doi = entry.get("doi")
        if not doi:
            return
        remaining = MAX_FULLTEXT_WORDS - len(entry["content_for_embedding"].split())
        if remaining <= 0:
            return
        excerpt = await _fetch_oa_fulltext_excerpt(client, doi, entry.get("url"), remaining)
        if excerpt:
            entry["content_for_embedding"] = f"{entry['content_for_embedding']}\n\n{excerpt}".strip()

    await asyncio.gather(*[_supplement_with_oa_fulltext(entry) for entry in out])

    logger.info(f"[crossref] fetched {len(out)} items")
    return out


_WIKI_USER_AGENT = (
    "cancerbot/1.0 (medical-rag-assistant; "
    + os.getenv("EMAIL_FROM", "contact@cancerbot.app")
    + ")"
)

_wiki = wikipediaapi.Wikipedia(
    user_agent=_WIKI_USER_AGENT,
    language="en",
    extract_format=wikipediaapi.ExtractFormat.WIKI,
)

_WIKI_SEARCH_URL = "https://en.wikipedia.org/w/api.php"


def _strip_wiki_html(s: str) -> str:
    return _html.unescape(re.sub(r'<[^>]+>', '', s))


def _pick_oncology_title(candidates: list[dict]) -> str | None:
    """Return the title most relevant to oncology from Wikipedia search results."""
    for item in candidates:
        title = item.get("title") or ""
        snippet = _strip_wiki_html(item.get("snippet") or "")
        combined = title.lower() + " " + snippet.lower()
        if title and any(kw in combined for kw in CANCER_KEYWORDS):
            return title
    # Fall back to highest-ranked result that has a title
    for item in candidates:
        title = item.get("title")
        if title:
            return title
    return None


def _wiki_search(term: str, limit: int = 5, client: httpx.Client | None = None) -> list[dict]:
    """Call Wikipedia's search API and return result items.

    Pass a shared `httpx.Client` (see `_search_wikipedia_sources`) to reuse one
    keep-alive connection across all per-term searches instead of opening a
    fresh TLS connection per call. Falls back to the module-level `httpx.get`
    when no client is given (standalone callers, tests).
    """
    get = client.get if client is not None else httpx.get
    delay = 1.0
    for attempt in range(_RETRY_MAX):
        try:
            resp = get(
                _WIKI_SEARCH_URL,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": term,
                    "srlimit": limit,
                    "format": "json",
                    "utf8": 1,
                },
                headers={"User-Agent": _WIKI_USER_AGENT},
                timeout=8,
            )
            if resp.status_code in _RETRYABLE_HTTP and attempt < _RETRY_MAX - 1:
                logger.warning("[wikipedia] search status=%d for term='%s', retry %d/%d", resp.status_code, term, attempt + 1, _RETRY_MAX)
                time.sleep(delay + random.uniform(0, 0.5))
                delay *= 2
                continue
            resp.raise_for_status()
            return resp.json().get("query", {}).get("search", [])
        except (httpx.TimeoutException, httpx.NetworkError, httpx.ConnectError) as exc:
            if attempt < _RETRY_MAX - 1:
                logger.warning("[wikipedia] search transient error for term='%s', retry %d/%d: %s", term, attempt + 1, _RETRY_MAX, exc)
                time.sleep(delay + random.uniform(0, 0.5))
                delay *= 2
            else:
                logger.warning("[wikipedia] search API error for term='%s': %s", term, exc)
                return []
        except Exception as e:
            logger.warning("[wikipedia] search API error for term='%s': %s", term, e)
            return []
    return []


async def _search_wikipedia_sources(
    terms: list[str],
    max_results: int = 3,
    entity_groups: list[dict] | None = None,
) -> list[dict]:
    if not terms:
        return []

    def _fetch() -> list[dict]:
        # Each term gets its own independent page lookup, so a flat list where
        # one entity's synonyms dominate wastes lookups on near-duplicate
        # pages instead of covering distinct entities in the message.
        batch = _representative_terms(entity_groups, terms)[:10]
        out: list[dict] = []
        seen: set[str] = set()
        # One shared client so all per-term search calls reuse a single
        # keep-alive connection instead of a TLS handshake each. (The
        # wikipediaapi _wiki.page() calls below use their own urllib client
        # and aren't poolable through this.)
        with httpx.Client() as client:
            for term in batch:
                if len(out) >= max_results:
                    break
                try:
                    candidates = _wiki_search(term, client=client)
                    title = _pick_oncology_title(candidates) if candidates else term
                    page = _wiki.page(title)
                    if not page.exists():
                        page = _wiki.page(term)
                        if not page.exists():
                            continue
                    if page.title in seen:
                        continue
                    seen.add(page.title)
                    summary = (page.summary or "").strip()
                    if len(summary.split()) < MIN_FULLTEXT_WORDS:
                        continue
                    out.append(
                        {
                            "source_type": "wikipedia",
                            "pmid": None,
                            "doi": None,
                            "title": page.title,
                            "content_for_embedding": f"{page.title}\n\n{summary}",
                            "abstract_source": "wikipedia",
                            "url": page.fullurl,
                        }
                    )
                except Exception as e:
                    logger.warning(f"[wikipedia] error for term='{term}': {e}")
                    continue

        logger.info("[wikipedia] fetched %d pages", len(out))
        return out

    return await asyncio.to_thread(_fetch)


def _embed_and_index_sources(
    sources: list[dict],
    terms: list[str] | None = None,
    entity_groups: list[dict] | None = None,
) -> tuple[int, int]:
    if not sources:
        return 0, 0

    db = dbConnector()
    db.create_index("sources_index")
    indexed = 0
    skipped = 0
    clean_terms = [t.strip() for t in (terms or []) if t and len(t.strip()) >= 2]

    # Disease areas come from the categories the NLP service attached to each
    # extracted entity (see nlp_service/synonyms.py:get_category). The backend
    # can't compute these itself — synonyms.py lives in the separate
    # nlp-service container — so they ride along on entity_groups.
    disease_areas = sorted({
        (g.get("category") or "").strip().lower()
        for g in (entity_groups or [])
        if (g.get("category") or "").strip()
    })

    # Assign stable base IDs and deduplicate within the batch. Also track DOIs
    # seen so far — _stable_source_id prefers pmid over doi, so the same real
    # article can surface as pmid:X from PubMed and doi:Y from CrossRef in the
    # same batch, and a bare base_id check wouldn't catch that.
    candidate: list[tuple[str, dict]] = []
    seen_base_ids: set[str] = set()
    seen_dois: set[str] = set()
    for source in sources:
        content = (source.get("content_for_embedding") or "").strip()
        if len(content.split()) < MIN_FULLTEXT_WORDS:
            logger.debug(f"[index] skipping source '{source.get('title','?')[:60]}' — content too short")
            skipped += 1
            continue
        base_id = _stable_source_id(source)
        doi = (source.get("doi") or "").strip().lower()
        if base_id in seen_base_ids:
            logger.debug(f"[index] skipping duplicate base_id={base_id}")
            skipped += 1
            continue
        if doi and doi in seen_dois:
            logger.debug(f"[index] skipping in-batch DOI duplicate doi={doi} base_id={base_id}")
            skipped += 1
            continue
        seen_base_ids.add(base_id)
        if doi:
            seen_dois.add(doi)
        candidate.append((base_id, source))

    # Check which base IDs are already indexed (any chunk present)
    candidate_ids = [bid for bid, _ in candidate]
    already_indexed = db.existing_base_source_ids(candidate_ids)

    # Catch a candidate whose DOI is already indexed under a *different*
    # base_id (the cross-batch version of the in-batch check above).
    candidate_dois = {
        (source.get("doi") or "").strip().lower()
        for _, source in candidate
        if (source.get("doi") or "").strip()
    }
    existing_doi_base_ids = db.existing_doi_base_ids(candidate_dois) if candidate_dois else {}
    doi_duplicate_base_ids = {
        base_id for base_id, source in candidate
        if (source.get("doi") or "").strip().lower() in existing_doi_base_ids
    }
    if doi_duplicate_base_ids:
        logger.info(
            "[index] %d candidate(s) skipped — DOI already indexed under a different base_id: %s",
            len(doi_duplicate_base_ids), sorted(doi_duplicate_base_ids),
        )
    already_indexed = already_indexed | doi_duplicate_base_ids

    new_ids = [bid for bid in candidate_ids if bid not in already_indexed]
    logger.info(
        "[index] candidates=%d already_indexed=%d to_index=%d — already_indexed=%s",
        len(candidate_ids), len(already_indexed), len(new_ids), sorted(already_indexed),
    )

    # Build every chunk document first, then embed and write them as one batch.
    # Embedding chunk-by-chunk and indexing each with refresh=True cost one
    # Ollama round trip and one forced Lucene refresh per chunk — dozens per
    # chat message.
    pending_docs: list[dict] = []
    for base_id, source in candidate:
        if base_id in already_indexed:
            logger.info("[index] skip %s (already indexed)", base_id)
            skipped += 1
            continue
        full_text = (source.get("content_for_embedding") or "").strip()
        full_text_word_count = len(full_text.split())
        chunks = _chunk_text(full_text)
        pub_types = _normalise_pub_types(source.get("pub_types"))
        pub_year = _coerce_pub_year(source.get("year"))
        evidence_level = _derive_evidence_level(pub_types)
        logger.info("[index] indexing %s — %d chunk(s)", base_id, len(chunks))

        for chunk_index, chunk_text in enumerate(chunks):
            pending_docs.append({
                "id": f"{base_id}:c{chunk_index}",
                "source_id": base_id,
                "chunk_index": chunk_index,
                "source_type": source.get("source_type") or "source",
                "pmid": source.get("pmid"),
                "doi": source.get("doi"),
                "nct": source.get("nct"),
                "title": source.get("title"),
                "full_text": full_text,
                "full_text_word_count": full_text_word_count,
                "content_for_embedding": chunk_text,
                "tags": clean_terms,
                "disease_areas": disease_areas,
                "pub_types": pub_types,
                "pub_year": pub_year,
                "evidence_level": evidence_level,
                "abstract_source": source.get("abstract_source") or source.get("source_type"),
                "url": source.get("url"),
            })

    if not pending_docs:
        return indexed, skipped

    try:
        embeddings: list = []
        for start in range(0, len(pending_docs), _EMBED_BATCH_SIZE):
            batch = pending_docs[start : start + _EMBED_BATCH_SIZE]
            embeddings.extend(OllamaConnector.embed_texts([d["content_for_embedding"] for d in batch]))
    except Exception as e:
        logger.warning(f"[index] batch embedding failed for {len(pending_docs)} chunk(s): {e}")
        return indexed, skipped + len(pending_docs)

    for doc, embedding in zip(pending_docs, embeddings):
        doc["embedding"] = embedding

    try:
        bulk_indexed, errors = db.bulk_index_to_db("sources_index", pending_docs)
    except Exception as e:
        logger.warning(f"[index] bulk index failed for {len(pending_docs)} chunk(s): {e}")
        return indexed, skipped + len(pending_docs)

    indexed += bulk_indexed
    skipped += len(errors)
    for err in errors:
        logger.warning(f"[index] failed to index chunk: {err}")
    logger.info("[index] bulk indexed %d chunk(s), %d failed", bulk_indexed, len(errors))

    return indexed, skipped


async def _timed(coro, stage: str, **extra):
    """Times one leg of a concurrent asyncio.gather (e.g. one external search
    source) without losing its concurrency — the coroutine still runs
    alongside its siblings, this just wraps it in timed_stage."""
    async with timed_stage(stage, **extra):
        return await coro


async def search_external_sources(terms: list[str], entity_groups: list[dict]) -> dict[str, list[dict]]:
    """Query PubMed, CrossRef, Wikipedia and ClinicalTrials.gov concurrently.
    Shared by search_and_embed and the background refresh job
    (src/jobs/external_sources.py), so both run exactly the same search."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
        # Each leg is individually timed (via _timed) rather than just timing
        # the gather as a whole — that would only ever report the slowest
        # source's duration, hiding the other three entirely.
        pubmed, crossref, wikipedia, clinicaltrials = await asyncio.gather(
            _timed(_search_pubmed_sources(client, terms, max_results=10, entity_groups=entity_groups), 'search_pubmed'),
            _timed(_search_crossref_sources(client, terms, max_results=10, entity_groups=entity_groups), 'search_crossref'),
            _timed(_search_wikipedia_sources(terms, max_results=3, entity_groups=entity_groups), 'search_wikipedia'),
            _timed(_search_clinicaltrials_sources(client, terms, max_results=3, entity_groups=entity_groups), 'search_clinicaltrials'),
        )
    return {"pubmed": pubmed, "crossref": crossref, "wikipedia": wikipedia, "clinicaltrials": clinicaltrials}


def record_external_search_results(db, external_data: dict) -> None:
    """Write one external_search_results row per API from a search's
    external_search_data. Used by the request path and the background
    refresh job; failures are logged and rolled back, never raised."""
    if not external_data:
        return
    try:
        from src.db.models import ExternalSearchResult
        original_query = external_data.get('original_query', '') or ''
        extracted_terms = external_data.get('extracted_terms', [])

        for source_type in ['pubmed', 'crossref', 'wikipedia', 'clinicaltrials']:
            results = external_data.get(f'{source_type}_sources', [])

            top_title = None
            top_url = None
            if results:
                first = results[0]
                top_title = first.get("title") or first.get("pmid") or first.get("doi")
                top_url = first.get("url")

            db.add(ExternalSearchResult(
                conversation_id=external_data.get('conversation_id'),
                message_id=external_data.get('message_id'),
                search_query=original_query[:500],
                source=source_type,
                extracted_terms=",".join(extracted_terms) if extracted_terms else None,
                result_count=len(results),
                indexed_count=len(results),
                skipped_count=0,
                top_result_title=str(top_title)[:500] if top_title else None,
                top_result_url=str(top_url)[:500] if top_url else None,
            ))
        db.commit()
    except Exception:
        logger.exception("[search] failed to record external search results")
        db.rollback()


def retrieval_inputs(
    entity_groups: list[dict],
    terms: list[str],
    rewritten_query: str,
    url_context_items: list[dict] | None = None,
    raw_text: str | None = None,
) -> tuple[str, str, list[str]]:
    """(lexical query, dense query, disease areas) for run_retrieval — the
    same derivation for the local-first check and the post-search retrieval.

    The lexical query prefers one representative term per entity over the
    raw message (noise words like "tell" skew BM25) and over the fully
    synonym-expanded list (a heavily-synonymed entity would bury a source
    that's about both entities). The dense query is the natural (history-
    resolved) question, since the embedding model is trained on sentences;
    rank fusion keeps the two halves independent. A message that was just a
    URL searches on the fetched page's title for both."""
    retrieval_terms = _representative_terms(entity_groups, terms)
    retrieval_query = ' '.join(retrieval_terms) if retrieval_terms else rewritten_query
    if url_context_items:
        first_title = (url_context_items[0].get('title') or '').strip()
        if first_title and first_title != raw_text:
            retrieval_query = first_title
    dense_query = retrieval_query if url_context_items else (rewritten_query or retrieval_query)
    # Disease areas of the query's own entities (e.g. "brain cancer" for GBM)
    # let retrieval boost sources tagged with the same area.
    disease_areas = sorted({
        (g.get('category') or '').strip().lower()
        for g in entity_groups
        if (g.get('category') or '').strip()
    })
    return retrieval_query, dense_query, disease_areas


def refresh_job_id(terms: list[str]) -> str:
    """Deterministic arq job id for a set of search terms. arq refuses a
    second job with an id that is still queued, running or holding a result
    (kept an hour by default), so repeat questions on one topic trigger at
    most one background search per hour instead of one each."""
    key = "\n".join(sorted({t.strip().lower() for t in terms if t.strip()}))
    return "refresh-sources-" + hashlib.sha1(key.encode()).hexdigest()[:16]


async def _try_local_first(
    *,
    terms: list[str],
    entity_groups: list[dict],
    search_text: str | None,
    emit: StageEmitter,
    conversation,
    original_query: str,
) -> dict | None:
    """Search the saved corpus; when it already answers the question (see
    src/retrieval/__init__.py:sufficiency), return the retrieval result to
    answer from and enqueue the skipped external search as a background job.
    Returns None — "do the full external search now" — on a miss or on any
    error, so a failure here never costs more than the normal path."""
    await emit("checking_saved_sources", {})
    retrieval_query, dense_query, disease_areas = retrieval_inputs(entity_groups, terms, search_text or '')
    try:
        async with timed_stage('local_first_check'):
            context = await asyncio.to_thread(
                retrieve_if_sufficient, retrieval_query, disease_areas, dense_query, entity_groups,
            )
    except Exception:
        logger.exception("[local-first] check failed; searching the external APIs instead")
        return None
    if context is None:
        return None

    await emit("using_saved_sources", {"sources": len(context.get("sources_ids", []))})
    messages = list(getattr(conversation, "messages", []) or [])
    last_msg = messages[-1] if messages else None
    from src.queue import enqueue
    await enqueue(
        "refresh_external_sources_job",
        terms=terms,
        entity_groups=entity_groups,
        conversation_id=str(getattr(conversation, 'id', '') or '') or None,
        message_id=str(getattr(last_msg, 'id', '') or '') or None,
        original_query=original_query,
        _job_id=refresh_job_id(terms),
    )
    return context


async def search_and_embed(
    conversation,
    emit: StageEmitter = _emit_noop,
    latest_text_override: str | None = None,
) -> dict[str, Any]:
    """latest_text_override replaces the newest message's text for search
    (it's still resolved against history) — used when only part of that
    message should drive retrieval, e.g. the general half of a question that
    also asks about the user's own saved profile."""
    messages = list(getattr(conversation, "messages", []) or [])

    # Get the last 4 messages
    last_messages = messages[-4:]
    # Extract text content from messages for later use
    message_texts = [str(getattr(m, "content", "") or "").strip() for m in last_messages]
    message_texts = [t for t in message_texts if t]

    await emit("analyzing_recent_messages", {"messages_considered": len(last_messages)})
    if not last_messages:
        logger.warning(f"[search_and_embed] No messages found, returning empty")
        return {
            "terms": [],
            "latest_terms": [],
            "rewritten_query": None,
            "pubmed_found": 0,
            "crossref_found": 0,
            "indexed": 0,
            "skipped": 0,
        }

    # Older messages in context can reuse their own cached extracted_terms
    # (set back when each was originally processed) to avoid re-calling the
    # NLP service. The *current* message is always freshly extracted here —
    # conversations.py already saves a flat extracted_terms cache on it
    # before search_and_embed runs, and reusing that cache would skip
    # entity_groups entirely, since it has no per-entity synonym grouping
    # preserved. entity_groups matters most for the message the user is
    # actually asking about right now, so it can't be skipped.
    history_messages = last_messages[:-1]
    latest_text = (latest_text_override or '').strip() or (message_texts[-1] if message_texts else None)

    history_stored_terms: list[str] = []
    for msg in history_messages:
        msg_terms = getattr(msg, 'extracted_terms', None)
        if msg_terms and isinstance(msg_terms, list):
            history_stored_terms.extend(msg_terms)
    history_stored_terms = [t for t in _dedupe_terms(history_stored_terms) if t.lower() not in _TERM_STOP_WORDS]

    # A follow-up like "what can block these pathways?" names nothing itself
    # — scispaCy has no entity to find in "these" — so NLP extraction and the
    # embedding query both end up blind unless the question is first resolved
    # against recent turns. This is retrieval-time context; _build_prompt's
    # history (generation-time) is separate and doesn't help retrieval, which
    # already ran before the LLM ever sees the message.
    search_text = latest_text
    if latest_text and history_messages:
        history_pairs = [
            (str(getattr(m, 'role', 'user') or 'user'), str(getattr(m, 'content', '') or ''))
            for m in history_messages
        ]
        async with timed_stage('rewrite_query_with_history'):
            search_text = await OllamaConnector.rewrite_query_with_history(history_pairs, latest_text)
        if search_text != latest_text:
            logger.info("[search_and_embed] rewrote query for retrieval: %r -> %r", latest_text, search_text)

    entity_groups: list[dict] = []
    if search_text:
        provider = _search_terms_provider()
        await emit("extracting_search_terms", {"source": provider})
        async with timed_stage('extract_search_terms', provider=provider):
            if provider == "llm":
                # Semantic, meaning-based medical terms from the LLM, with NLP
                # extraction as the on-failure fallback (inside the helper).
                latest_terms, latest_groups = await _generate_search_term_groups(search_text)
            else:
                latest_terms, latest_groups = await _extract_term_groups_from_message(search_text)
        entity_groups = _merge_entity_groups([latest_groups])
    else:
        latest_terms = []

    terms = _dedupe_terms([*history_stored_terms, *latest_terms])

    if not terms:
        logger.warning("[nlp] no terms extracted, falling back to word extraction")
        fallback_terms = []
        for text in message_texts:
            words = text.split()
            meaningful = [w.lower().strip('?.,!;:').strip() for w in words if len(w) >= 3]
            meaningful = [w for w in meaningful if w and w.lower() not in {
                'the', 'and', 'or', 'is', 'are', 'was', 'were', 'be', 'been',
                'what', 'that', 'this', 'from', 'with', 'for', 'but', 'not',
                'has', 'have', 'had', 'can', 'could', 'will', 'would', 'should',
                'may', 'might', 'do', 'does', 'did', 'get', 'got', 'use', 'used',
                'how', 'why', 'when', 'where', 'who', 'which', 'there', 'here',
                'also', 'just', 'very', 'more', 'most', 'such', 'than', 'then',
                'about', 'like', 'into', 'over', 'after', 'some', 'any', 'all',
            }]
            fallback_terms.extend(meaningful)
        terms = _dedupe_terms(fallback_terms)

    # Detect and fetch any URLs found in recent messages
    message_urls = _extract_urls_from_texts(message_texts)
    url_context_items: list[dict] = []  # raw fetch results — returned for direct context injection
    url_sources: list[dict] = []        # converted shape for indexing
    if message_urls:
        await emit("fetching_urls", {"count": len(message_urls), "urls": message_urls})
        async with timed_stage('fetch_urls', url_count=len(message_urls)):
            url_context_items = await fetch_url_contents(message_urls)
        url_sources = [_url_fetch_to_source(r) for r in url_context_items]

    # Strip URL-shaped strings so they are not sent as PubMed/CrossRef/Wikipedia queries
    terms = _filter_url_terms(terms)

    await emit("terms_ready", {"terms_count": len(terms), "terms": terms[:20]})

    if not terms and not url_sources:
        logger.warning("[search_and_embed] no terms or URL sources, aborting search")
        return {
            "terms": [],
            # Callers cache this on the message; keep the key present on every
            # return path so its absence never silently means "no extraction ran".
            "latest_terms": [],
            "rewritten_query": search_text,
            "pubmed_found": 0,
            "crossref_found": 0,
            "wikipedia_found": 0,
            "clinicaltrials_found": 0,
            "indexed": 0,
            "skipped": 0,
        }

    # Local-first: when the saved corpus already answers the question, skip
    # the four external APIs and the embed/index step for this request, and
    # hand the search to a background job instead so the corpus still grows
    # (see _try_local_first). URLs always take the full path — their pages
    # are fetched and indexed above regardless.
    if terms and not url_sources and local_first_enabled():
        local_context = await _try_local_first(
            terms=terms,
            entity_groups=entity_groups,
            search_text=search_text,
            emit=emit,
            conversation=conversation,
            original_query=message_texts[-1] if message_texts else "",
        )
        if local_context is not None:
            return {
                "terms": terms,
                "latest_terms": latest_terms,
                "entity_groups": entity_groups,
                "rewritten_query": search_text,
                "url_found": 0,
                "url_context_items": [],
                "pubmed_found": 0,
                "crossref_found": 0,
                "wikipedia_found": 0,
                "clinicaltrials_found": 0,
                "indexed": 0,
                "skipped": 0,
                "local_context": local_context,
            }

    # Search for sources using the terms (skip external search if only URLs were provided)
    pubmed_sources: list[dict] = []
    crossref_sources: list[dict] = []
    wikipedia_sources: list[dict] = []
    clinicaltrials_sources: list[dict] = []
    if terms:
        # PubMed/CrossRef/Wikipedia/ClinicalTrials run concurrently, so a
        # single event reflects the actual state better than four that flip
        # past in a few ms. Per-source counts still arrive in found_sources.
        await emit("searching_the_internet", {"sources": ["pubmed", "crossref", "wikipedia", "clinicaltrials"]})
        found = await search_external_sources(terms, entity_groups)
        pubmed_sources = found["pubmed"]
        crossref_sources = found["crossref"]
        wikipedia_sources = found["wikipedia"]
        clinicaltrials_sources = found["clinicaltrials"]

    await emit(
        "found_sources",
        {
            "url_found": len(url_sources),
            "pubmed_found": len(pubmed_sources),
            "crossref_found": len(crossref_sources),
            "wikipedia_found": len(wikipedia_sources),
            "clinicaltrials_found": len(clinicaltrials_sources),
            "total_found": (
                len(url_sources) + len(pubmed_sources) + len(crossref_sources)
                + len(wikipedia_sources) + len(clinicaltrials_sources)
            ),
        },
    )

    # Prepare data for external search recording (will be recorded in sync context by caller)
    original_query = message_texts[-1] if message_texts else "unknown"
    conv_id = getattr(conversation, 'id', None)
    # Get the last message (user's message that triggered the search)
    last_msg = messages[-1] if messages else None
    msg_id = getattr(last_msg, 'id', None) if last_msg else None

    logger.info(
        f"[search] pubmed={len(pubmed_sources)} crossref={len(crossref_sources)} "
        f"wikipedia={len(wikipedia_sources)} clinicaltrials={len(clinicaltrials_sources)} url={len(url_sources)}"
    )

    merged_sources = [*url_sources, *pubmed_sources, *crossref_sources, *wikipedia_sources, *clinicaltrials_sources]
    await emit("embedding_and_indexing_sources", {"total_sources": len(merged_sources)})
    async with timed_stage('embed_and_index_sources', total_sources=len(merged_sources)):
        indexed, skipped = await asyncio.to_thread(_embed_and_index_sources, merged_sources, terms, entity_groups)
    await emit("sources_indexed", {"indexed": indexed, "skipped": skipped})
    logger.info(f"[search] indexed={indexed} skipped={skipped}")

    return {
        "terms": terms,
        "latest_terms": latest_terms,
        "entity_groups": entity_groups,
        "rewritten_query": search_text,
        "url_found": len(url_sources),
        "url_context_items": url_context_items,
        "pubmed_found": len(pubmed_sources),
        "crossref_found": len(crossref_sources),
        "wikipedia_found": len(wikipedia_sources),
        "clinicaltrials_found": len(clinicaltrials_sources),
        "indexed": indexed,
        "skipped": skipped,
        "external_search_data": {
            "original_query": original_query,
            "conversation_id": conv_id,
            "message_id": msg_id,
            "pubmed_sources": pubmed_sources,
            "crossref_sources": crossref_sources,
            "wikipedia_sources": wikipedia_sources,
            "clinicaltrials_sources": clinicaltrials_sources,
            "extracted_terms": terms,
        },
    }


CANCER_KEYWORDS: frozenset[str] = frozenset({
    # Disease terms
    "cancer", "carcinoma", "sarcoma", "lymphoma", "leukemia", "melanoma",
    "glioma", "glioblastoma", "myeloma", "mesothelioma", "neuroblastoma",
    "blastoma", "adenocarcinoma", "squamous cell", "neoplasm", "neoplasia",
    "tumor", "tumour", "malignant", "malignancy", "metastasis", "metastatic",
    "onco", "oncology", "oncologist", "oncogene",
    # Treatment
    "chemotherapy", "radiotherapy", "immunotherapy", "targeted therapy",
    "checkpoint inhibitor", "car-t", "car t", "stem cell transplant",
    "radiation therapy", "surgery", "resection", "biopsy",
    # Molecular / pathway
    "apoptosis", "angiogenesis", "tumor suppressor", "p53", "brca", "egfr",
    "her2", "pd-l1", "pd-1", "ctla-4", "mtor", "kras", "ras", "vegf",
    "cell proliferation", "cell cycle", "dna repair", "mutation", "biomarker",
    # Specific cancer types
    "breast cancer", "lung cancer", "prostate cancer", "colon cancer",
    "colorectal cancer", "pancreatic cancer", "ovarian cancer",
    "cervical cancer", "gastric cancer", "liver cancer", "thyroid cancer",
    "kidney cancer", "bladder cancer", "brain tumor", "skin cancer",
    "blood cancer", "bone cancer", "endometrial cancer",
    # manually added terms that are highly indicative of cancer relevance
    "carcinogenesis", "tumor microenvironment", "cancer stem cell","ferroptosis", "epithelial-mesenchymal transition", 
    "ctc", "circulating tumor cell", "marker of invasiveness", "tumor heterogeneity", "liquid biopsy", "tumor mutational burden", "microsatellite instability", "cancer-associated fibroblast", "tumor-infiltrating lymphocyte", "tumor-associated macrophage", "cancer immunoediting", "tumor angiogenesis", "oncogenic driver", "tumor suppressor gene", "cancer-testis antigen", "tumor neoantigen", "cancer vaccine target", "tumor immune evasion", "cancer dormancy", "tumor progression", "cancer cachexia", "tumor lysis syndrome",

})


def _is_cancer_related(terms: list[str]) -> bool:
    """Return True if any extracted term overlaps with the cancer keyword set."""
    normalized = {t.lower().strip() for t in terms}
    if normalized & CANCER_KEYWORDS:
        return True
    # Also check if a keyword is a substring of a term (e.g. "cancer" in "cancerous")
    # Note: intentionally NOT checking `term in kw` — short NLP tokens (e.g. "as", "or")
    # are substrings of many keywords and cause false positives.
    for term in normalized:
        for kw in CANCER_KEYWORDS:
            if kw in term:
                return True
    return False


_DOI_IN_URL_RE = re.compile(r'(10\.\d{4,}/[^\s?#&"\'<>]+)', re.IGNORECASE)
_NATURE_ARTICLE_RE = re.compile(r'nature\.com/articles/(s\d[\w-]+)', re.IGNORECASE)
_PUBMED_PMID_RE = re.compile(r'(?:pubmed\.ncbi\.nlm\.nih\.gov|ncbi\.nlm\.nih\.gov/pubmed)/(\d+)', re.IGNORECASE)


def _extract_doi_from_url(url: str) -> str | None:
    """Return a DOI if one can be extracted from a publisher URL, otherwise None."""
    # Generic: DOI appears verbatim in the URL path (Springer, Wiley, ACS, PLOS, BMC, …)
    m = _DOI_IN_URL_RE.search(url)
    if m:
        return m.group(1).rstrip('.')
    # Nature family: articles/s41586-026-10612-6  →  10.1038/s41586-026-10612-6
    m = _NATURE_ARTICLE_RE.search(url)
    if m:
        return f"10.1038/{m.group(1)}"
    return None


def _extract_pmid_from_url(url: str) -> str | None:
    """Return a PubMed ID if the URL points to a PubMed article page."""
    m = _PUBMED_PMID_RE.search(url)
    return m.group(1) if m else None


async def _fetch_pubmed_by_pmid(client: httpx.AsyncClient, pmid: str) -> dict | None:
    """Fetch a PubMed article by PMID and return a source dict."""
    try:
        resp = await client.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
            params={"db": "pubmed", "id": pmid, "retmode": "xml"},
            timeout=httpx.Timeout(15.0),
        )
        resp.raise_for_status()
        root = _safe_fromstring(resp.text)
        article_xml = root.find(".//PubmedArticle")
        if article_xml is not None:
            return pubmed_article_xml_to_source(ET.tostring(article_xml, encoding="unicode"))
    except Exception as e:
        logger.warning(f"[fetch_url] PubMed PMID fetch failed pmid={pmid}: {e}")
    return None


async def _resolve_doi(client: httpx.AsyncClient, doi: str) -> dict | None:
    """Return {title, abstract, doi, url} for a DOI via CrossRef, then PubMed as fallback."""
    # CrossRef direct lookup
    try:
        resp = await client.get(
            f"https://api.crossref.org/works/{quote_plus(doi)}",
            timeout=httpx.Timeout(15.0),
        )
        if resp.status_code == 200:
            item = resp.json().get("message") or {}
            title_arr = item.get("title") or []
            raw_title = (title_arr[0] if title_arr else "").strip()
            title = _clean_crossref_text(raw_title) or raw_title
            abstract = _clean_crossref_text(item.get("abstract"))
            if title:
                logger.info(f"[doi] CrossRef resolved doi={doi}: '{title[:80]}'")
                return {
                    "title": title,
                    "abstract": abstract,
                    "doi": doi,
                    "url": item.get("URL") or f"https://doi.org/{doi}",
                }
    except Exception as e:
        logger.warning(f"[doi] CrossRef lookup failed doi={doi}: {e}")

    # PubMed fallback — search by DOI field
    try:
        esearch_resp = await client.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            params={"db": "pubmed", "retmode": "json", "retmax": 1, "term": f"{doi}[doi]"},
            timeout=httpx.Timeout(15.0),
        )
        esearch_resp.raise_for_status()
        id_list = (esearch_resp.json().get("esearchresult") or {}).get("idlist") or []
        if id_list:
            efetch_resp = await client.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                params={"db": "pubmed", "id": id_list[0], "retmode": "xml"},
                timeout=httpx.Timeout(15.0),
            )
            efetch_resp.raise_for_status()
            root = _safe_fromstring(efetch_resp.text)
            article_xml = root.find(".//PubmedArticle")
            if article_xml is not None:
                source = pubmed_article_xml_to_source(ET.tostring(article_xml, encoding="unicode"))
                if source.get("title"):
                    logger.info(f"[doi] PubMed resolved doi={doi}: '{source.get('title','')[:80]}'")
                    return {
                        "title": source.get("title"),
                        "abstract": source.get("abstract"),
                        "doi": doi,
                        "url": f"https://doi.org/{doi}",
                    }
    except Exception as e:
        logger.warning(f"[doi] PubMed lookup failed doi={doi}: {e}")

    return None


async def _unpaywall_oa_url(client: httpx.AsyncClient, doi: str) -> str | None:
    """Return the best open-access full-text URL for a DOI via Unpaywall, or None."""
    email = os.getenv("UNPAYWALL_EMAIL", "").strip()
    if not email:
        return None
    try:
        resp = await client.get(
            f"https://api.unpaywall.org/v2/{quote_plus(doi)}",
            params={"email": email},
            timeout=httpx.Timeout(10.0),
        )
        if resp.status_code == 200:
            best = resp.json().get("best_oa_location") or {}
            oa_url = best.get("url_for_landing_page") or best.get("url") or best.get("url_for_pdf")
            if oa_url:
                logger.info(f"[unpaywall] OA URL for doi={doi}: {oa_url}")
                return oa_url
    except Exception as e:
        logger.warning(f"[unpaywall] Failed doi={doi}: {e}")
    return None


_SCRAPE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_9_3) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/35.0.1916.47 Safari/537.36"
    )
}
_URL_FETCH_MAX_CHARS = 4000
MAX_FULLTEXT_WORDS = 500


def _scrape_html(content: bytes, encoding: str, fallback_title: str) -> tuple[str, str]:
    html = content.decode(encoding, errors="replace")
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    t = soup.title.string.strip() if soup.title and soup.title.string else fallback_title
    body = " ".join(soup.get_text(separator=" ").split())[:_URL_FETCH_MAX_CHARS]
    return t, body


async def _fetch_oa_fulltext_excerpt(
    client: httpx.AsyncClient, doi: str, exclude_url: Optional[str], max_words: int
) -> Optional[str]:
    """Best-effort open-access full-text excerpt for a DOI via Unpaywall, capped at max_words words."""
    if max_words <= 0:
        return None
    oa_url = await _unpaywall_oa_url(client, doi)
    if not oa_url or oa_url == exclude_url:
        return None
    # oa_url comes from Unpaywall, i.e. third-party data — it gets the same
    # validation as a user-supplied URL rather than being trusted.
    try:
        resp = await _safe_get(client, oa_url, headers=_SCRAPE_HEADERS, timeout=httpx.Timeout(15.0))
        if resp is None or resp.status_code >= 400:
            return None
        _, text = await asyncio.to_thread(_scrape_html, resp.content, resp.encoding or "utf-8", "")
        if text:
            excerpt = " ".join(text.split()[:max_words])
            if excerpt:
                logger.info(f"[oa-fulltext] doi={doi} excerpt {len(excerpt.split())} words from {oa_url}")
                return excerpt
    except Exception as e:
        logger.warning(f"[oa-fulltext] scrape failed doi={doi} url={oa_url}: {e}")
    return None


async def fetch_url_contents(urls: list[str]) -> list[dict]:
    """Fetch text content from a list of URLs and return context-ready dicts.

    For URLs with a resolvable DOI, uses CrossRef → PubMed → Unpaywall (OA scrape)
    to get structured title + abstract without hitting paywalls.
    Falls back to plain web scraping for all other URLs.

    Each returned item shape:
        {"id": "url:<sha1>", "content_for_embedding": "<text>", "title": "...", "url": "...", "cancer_related": bool}
    """

    async def _fetch_one(client: httpx.AsyncClient, url: str) -> dict | None:
        title: str | None = None
        text: str | None = None
        pmid: str | None = None
        doi: str | None = None

        # Single choke point for every caller. The message-text path pre-filters
        # with _is_safe_url, but `req.urls` arrives straight from the request
        # body with only a scheme check, so validation has to live here or it
        # can be skipped entirely.
        if not await _validate_fetch_target(url):
            logger.warning("[fetch_url] refusing to fetch blocked URL: %s", url[:120])
            return None

        # --- Path 0: PubMed URL — extract PMID and fetch structured abstract ---
        pmid = _extract_pmid_from_url(url)
        if pmid:
            source = await _fetch_pubmed_by_pmid(client, pmid)
            if source:
                title = source.get("title")
                abstract = source.get("abstract") or ""
                doi = source.get("doi")
                if abstract:
                    text = f"{title}\n\n{abstract}" if title else abstract
                    logger.info(f"[fetch_url] PMID path succeeded for {url} pmid={pmid} ({len(text)} chars)")

        # --- Path 1: DOI-based resolution (structured, paywall-free) ---
        if not text:
            doi = doi or _extract_doi_from_url(url)
            if doi:
                resolved = await _resolve_doi(client, doi)
                if resolved:
                    title = resolved.get("title")
                    abstract = resolved.get("abstract") or ""
                    if abstract:
                        text = f"{title}\n\n{abstract}" if title else abstract
                        logger.info(f"[fetch_url] DOI path succeeded for {url} ({len(text)} chars)")

                # No abstract from CrossRef/PubMed — try Unpaywall for an OA URL to scrape
                if not text:
                    oa_url = await _unpaywall_oa_url(client, doi)
                    if oa_url and oa_url != url:
                        try:
                            oa_resp = await _safe_get(client, oa_url, headers=_SCRAPE_HEADERS)
                            if oa_resp is not None and oa_resp.status_code < 400:
                                oa_title, oa_text = await asyncio.to_thread(
                                    _scrape_html, oa_resp.content, oa_resp.encoding or "utf-8", title or url
                                )
                                if oa_text:
                                    title = title or oa_title
                                    text = oa_text
                                    logger.info(f"[fetch_url] Unpaywall OA scrape succeeded for {url} ({len(text)} chars)")
                        except Exception as e:
                            logger.warning(f"[fetch_url] OA scrape failed for {oa_url}: {e}")

        # --- Path 2: Plain web scraping fallback ---
        if not text:
            try:
                resp = await _safe_get(client, url, headers=_SCRAPE_HEADERS)
                if resp is not None and resp.status_code < 400:
                    page_title, page_text = await asyncio.to_thread(
                        _scrape_html, resp.content, resp.encoding or "utf-8", url
                    )
                    title = title or page_title
                    text = page_text or None
                    if text:
                        logger.info(f"[fetch_url] Web scrape fallback for {url} ({len(text)} chars)")
            except Exception as e:
                logger.warning(f"[fetch_url] Failed to fetch {url}: {type(e).__name__}: {e}")

        if not text:
            return None

        terms = await _extract_terms_from_message(text)
        cancer_related = _is_cancer_related(terms)
        logger.info(f"[fetch_url] {url} — cancer_related={cancer_related}, terms={terms[:6]}")

        content = text if cancer_related else (
            f"[WARNING: This source does not appear to be cancer-related. "
            f"Use with caution.]\n{text}"
        )

        # Prefer stable structured IDs: pmid > doi > url hash
        if pmid:
            doc_id = f"pmid:{pmid}"
        elif doi:
            doc_id = f"doi:{doi}"
        else:
            doc_id = "url:" + hashlib.sha1(url.encode("utf-8")).hexdigest()

        job_id = await asyncio.to_thread(_enqueue_url_classification, url=url, content_text=text, title=title)
        if job_id:
            from src.queue import enqueue
            await enqueue("classify_url_job", job_id=job_id)

        return {
            "id": doc_id,
            "pmid": pmid,
            "doi": doi,
            "source_type": "pubmed" if pmid else ("crossref" if doi else "url"),
            "content_for_embedding": content,
            "title": title or url,
            "url": url,
            "cancer_related": cancer_related,
        }

    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        results = await asyncio.gather(*[_fetch_one(client, u) for u in urls])

    return [r for r in results if r is not None]


def _enqueue_url_classification(*, url: str, content_text: str, title: str | None) -> str | None:
    """Insert a pending classification job row (the audit/status record —
    see src/jobs/url_classification.py). Returns the new job's id (str) so
    the caller can enqueue classify_url_job for it, or None on failure.
    Silently skips on error.
    """
    try:
        from src.db.session import SessionLocal
        from src.db.models import UrlClassificationJob
        with SessionLocal() as db:
            job = UrlClassificationJob(url=url, content_text=content_text, title=title)
            db.add(job)
            db.commit()
            logger.info(f"[url_queue] Enqueued classification job for {url}")
            return str(job.id)
    except Exception as e:
        logger.warning(f"[url_queue] Failed to enqueue job for {url}: {type(e).__name__}: {e}")
        return None
