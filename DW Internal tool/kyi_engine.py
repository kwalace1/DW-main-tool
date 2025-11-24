# kyi_engine.py

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Dict, Set, Optional, Iterable, Tuple
import math

###########################################################
# 1. DATA MODELS
###########################################################

@dataclass
class InvestorProfile:
    """
    Core normalized representation of an investor.

    This is what everything else works off of. Your enrichment layer
    should try to fill these fields from public sources.
    """
    id: str                         # internal ID in your system
    name: str
    headline: Optional[str] = None  # e.g. "Partner at XYZ Capital"
    bio: Optional[str] = None       # short description / thesis if available

    # Structured attributes
    sectors: Set[str] = field(default_factory=set)        # {"automotive", "SaaS", "healthcare"}
    stages: Set[str] = field(default_factory=set)         # {"pre-seed", "seed", "series-a", "growth"}
    geos: Set[str] = field(default_factory=set)           # {"US", "North America", "Philadelphia"}
    check_min_usd: Optional[int] = None                  # e.g. 50000
    check_max_usd: Optional[int] = None                  # e.g. 250000
    tags: Set[str] = field(default_factory=set)          # {"private-equity", "sports", "buyout"}

    # Metadata for traceability
    source_links: Dict[str, str] = field(default_factory=dict)  # {"linkedin": "...", "website": "..."}

    def normalized_check_range(self) -> Optional[Tuple[int, int]]:
        if self.check_min_usd is None and self.check_max_usd is None:
            return None
        return (
            self.check_min_usd or 0,
            self.check_max_usd or (self.check_min_usd or 0)
        )


@dataclass
class CompanyContext:
    """
    Information about the company looking for investors.
    Used to filter out obviously bad matches (e.g., Buffett for tiny coffee shop).
    """
    name: str
    sector: Optional[str] = None
    stage: Optional[str] = None           # "pre-revenue", "early", "growth", etc.
    geo: Optional[str] = None             # primary region/country
    revenue_usd: Optional[int] = None     # annual revenue
    raise_min_usd: Optional[int] = None   # target round size
    raise_max_usd: Optional[int] = None


###########################################################
# 2. PUBLIC DATA ENRICHMENT STUB
###########################################################

class PublicDataEnricher:
    """
    This class is responsible for turning "name + maybe LinkedIn URL"
    into a filled InvestorProfile using ONLY public/allowed data sources.

    You (or Cursor) wire this into:
      - your internal DB
      - 3rd-party investor databases (that you legally license)
      - public APIs
      - etc.
    """

    def __init__(self, api_keys: Optional[Dict[str, str]] = None):
        """
        Initialize with API keys for external services.
        api_keys should contain: 'crunchbase', 'pdl', 'clearbit', etc.
        """
        self.api_keys = api_keys or {}
        # Try to import requests if available
        try:
            import requests
            self.requests = requests
        except ImportError:
            self.requests = None

    def _safe_get(self, url: str, headers: Dict[str, str] = None, params: Dict[str, Any] = None):
        """Safely make HTTP GET request."""
        if not self.requests:
            return None
        try:
            resp = self.requests.get(url, headers=headers or {}, params=params or {}, timeout=12)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            pass
        return None

    def enrich_from_seed(
        self,
        investor_id: str,
        name: str,
        linkedin_url: Optional[str] = None,
        raw_notes: Optional[str] = None,
        email: Optional[str] = None,
    ) -> InvestorProfile:
        """
        Enrich investor profile from seed data using public APIs.
        Tries to pull real data from Crunchbase, People Data Labs, etc.
        """

        sectors: Set[str] = set()
        stages: Set[str] = set()
        geos: Set[str] = set()
        tags: Set[str] = set()
        check_min_usd: Optional[int] = None
        check_max_usd: Optional[int] = None
        headline: Optional[str] = None
        bio: Optional[str] = None
        source_links: Dict[str, str] = {}

        if linkedin_url:
            source_links["linkedin"] = linkedin_url

        # Try People Data Labs if email provided
        if email and self.api_keys.get("pdl") and self.requests:
            pdl_data = self._safe_get(
                "https://api.peopledatalabs.com/v5/person/enrich",
                headers={"X-API-Key": self.api_keys["pdl"]},
                params={"email": email},
            )
            if pdl_data and isinstance(pdl_data, dict):
                data = pdl_data.get("data", {})
                if data:
                    # Extract job title as headline
                    jobs = data.get("job_titles", [])
                    if jobs:
                        headline = jobs[0].get("title", "")
                    
                    # Extract location
                    locations = data.get("locations", [])
                    if locations:
                        country = locations[0].get("country", "")
                        if country:
                            geos.add(country.lower())
                    
                    # Extract company/industry info
                    companies = data.get("experiences", [])
                    for comp in companies[:3]:  # Look at recent companies
                        industry = comp.get("industry", "")
                        if industry:
                            sectors.add(industry.lower())

        # Try Crunchbase search if name provided
        if name and self.api_keys.get("crunchbase") and self.requests:
            cb_data = self._safe_get(
                "https://api.crunchbase.com/api/v4/searches/people",
                params={
                    "query": name,
                    "field_ids": "name,title,organization,primary_affiliation,location_identifiers",
                    "user_key": self.api_keys["crunchbase"],
                },
            )
            if cb_data and isinstance(cb_data, dict):
                entities = cb_data.get("entities", [])
                if entities:
                    # Use first result
                    props = entities[0].get("properties", {})
                    if props.get("title"):
                        headline = props["title"]
                    if props.get("primary_affiliation"):
                        org = props["primary_affiliation"]
                        # Try to infer sector from organization
                        if org:
                            # This is simplified - real implementation would look up org details
                            pass

        # Parse raw_notes for sectors/tags (fallback)
        if raw_notes:
            lowered = raw_notes.lower()
            sector_keywords = {
                "automotive": "automotive",
                "saas": "saas",
                "software": "software",
                "healthcare": "healthcare",
                "fintech": "fintech",
                "sports": "sports",
            }
            for keyword, sector in sector_keywords.items():
                if keyword in lowered:
                    sectors.add(sector)
            
            if "private equity" in lowered or "pe fund" in lowered:
                tags.add("private-equity")
            if "operator" in lowered:
                tags.add("operator")
            if "angel" in lowered:
                tags.add("angel")
            if "vc" in lowered or "venture capital" in lowered:
                tags.add("venture-capital")

        return InvestorProfile(
            id=investor_id,
            name=name,
            headline=headline,
            bio=bio or raw_notes,
            sectors=sectors,
            stages=stages,
            geos=geos,
            check_min_usd=check_min_usd,
            check_max_usd=check_max_usd,
            tags=tags,
            source_links=source_links,
        )

    def discover_investors_by_criteria(
        self,
        sectors: Optional[Set[str]] = None,
        stages: Optional[Set[str]] = None,
        geos: Optional[Set[str]] = None,
        limit: int = 20,
    ) -> List[InvestorProfile]:
        """
        Discover NEW investors from public sources based on criteria.
        This searches external APIs/databases for investors matching the criteria.
        """
        discovered: List[InvestorProfile] = []

        # Try Crunchbase search for investors in specific sectors
        if sectors and self.api_keys.get("crunchbase") and self.requests:
            for sector in list(sectors)[:3]:  # Limit to avoid too many API calls
                cb_data = self._safe_get(
                    "https://api.crunchbase.com/api/v4/searches/organizations",
                    params={
                        "query": f"{sector} investor",
                        "field_ids": "name,short_description,categories,location_identifiers",
                        "user_key": self.api_keys["crunchbase"],
                        "limit": limit // len(sectors) if sectors else limit,
                    },
                )
                if cb_data and isinstance(cb_data, dict):
                    entities = cb_data.get("entities", [])
                    for idx, entity in enumerate(entities[:limit]):
                        props = entity.get("properties", {})
                        org_name = props.get("name", f"Investor {idx}")
                        
                        # Extract categories as sectors
                        discovered_sectors = set()
                        categories = props.get("categories", [])
                        for cat in categories:
                            if isinstance(cat, dict):
                                discovered_sectors.add(cat.get("value", "").lower())
                        
                        # Extract location
                        discovered_geos = set()
                        locations = props.get("location_identifiers", [])
                        for loc in locations[:2]:
                            if isinstance(loc, dict):
                                country = loc.get("value", "")
                                if country:
                                    discovered_geos.add(country.lower())
                        
                        profile = InvestorProfile(
                            id=f"discovered_cb_{idx}_{hash(org_name) % 10000}",
                            name=org_name,
                            headline=props.get("short_description"),
                            bio=props.get("short_description"),
                            sectors=discovered_sectors or sectors,
                            stages=stages or set(),
                            geos=discovered_geos or geos,
                            check_min_usd=None,
                            check_max_usd=None,
                            tags=set(),
                            source_links={"crunchbase": f"https://www.crunchbase.com/organization/{props.get('identifier', '')}"},
                        )
                        discovered.append(profile)

        return discovered[:limit]


###########################################################
# 3. SIMILARITY FUNCTIONS
###########################################################

def jaccard_similarity(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 0.0
    intersection = len(a & b)
    union = len(a | b)
    return intersection / union if union else 0.0


def numeric_overlap_score(
    range_a: Optional[Tuple[int, int]],
    range_b: Optional[Tuple[int, int]],
) -> float:
    """
    Computes a 0–1 score based on how much two numeric ranges overlap.
    Used for check size ranges vs. raise size, etc.
    """
    if range_a is None or range_b is None:
        return 0.0
    a_min, a_max = range_a
    b_min, b_max = range_b

    overlap_min = max(a_min, b_min)
    overlap_max = min(a_max, b_max)

    if overlap_max <= overlap_min:
        return 0.0

    overlap = overlap_max - overlap_min
    span = max(a_max, b_max) - min(a_min, b_min)
    if span <= 0:
        return 0.0

    return overlap / span


def investor_to_investor_similarity(
    a: InvestorProfile,
    b: InvestorProfile,
    weights: Optional[Dict[str, float]] = None,
) -> float:
    """
    Compute how similar two investors are based on sectors, stages, geos, and tags.
    """

    if weights is None:
        weights = {
            "sector": 0.4,
            "stage": 0.25,
            "geo": 0.15,
            "tags": 0.2,
        }

    sector_score = jaccard_similarity(a.sectors, b.sectors)
    stage_score = jaccard_similarity(a.stages, b.stages)
    geo_score = jaccard_similarity(a.geos, b.geos)
    tag_score = jaccard_similarity(a.tags, b.tags)

    raw = (
        weights["sector"] * sector_score
        + weights["stage"] * stage_score
        + weights["geo"] * geo_score
        + weights["tags"] * tag_score
    )

    # Clamp to [0,1]
    return max(0.0, min(1.0, raw))


def investor_fit_for_company(
    investor: InvestorProfile,
    company: CompanyContext,
) -> float:
    """
    Does this investor make sense for THIS company at all?

    This prevents silly matches like Buffett for a tiny shop by
    enforcing simple sector / stage / check size sanity.
    """

    # Sector sanity – if company has sector, require non-zero overlap or give near zero
    sector_score = 0.0
    if company.sector:
        sector_score = jaccard_similarity(investor.sectors, {company.sector})

    # Geo sanity – soft preference
    geo_score = 0.0
    if company.geo:
        geo_score = jaccard_similarity(investor.geos, {company.geo})

    # Check size sanity – match investor's check to company's round
    check_score = 0.0
    inv_range = investor.normalized_check_range()
    if company.raise_min_usd and company.raise_max_usd:
        company_range = (company.raise_min_usd, company.raise_max_usd)
        check_score = numeric_overlap_score(inv_range, company_range)
    elif company.raise_min_usd and inv_range is not None:
        company_range = (company.raise_min_usd, company.raise_min_usd)
        check_score = numeric_overlap_score(inv_range, company_range)

    # Simple weighted combo
    weights = {
        "sector": 0.5,
        "geo": 0.2,
        "check": 0.3,
    }

    raw = (
        weights["sector"] * sector_score
        + weights["geo"] * geo_score
        + weights["check"] * check_score
    )

    return max(0.0, min(1.0, raw))


###########################################################
# 4. RECOMMENDATION ENGINE
###########################################################

class InvestorRecommendationEngine:
    """
    Core KYI recommendation logic.

    You give it:
      - a catalog of known InvestorProfile objects (your investor network)
      - a PublicDataEnricher (to build new profiles as investors are added)
    It gives you:
      - a way to find "people like X"
      - a way to find "investors that fit company Y"
    """

    def __init__(
        self,
        investors: Optional[Iterable[InvestorProfile]] = None,
        enricher: Optional[PublicDataEnricher] = None,
        enable_external_discovery: bool = True,
    ):
        self._investors: Dict[str, InvestorProfile] = {}
        if investors:
            for inv in investors:
                self._investors[inv.id] = inv

        self.enricher = enricher
        if self.enricher is None:
            self.enricher = PublicDataEnricher()
        self.enable_external_discovery = enable_external_discovery

    # ------------ Catalog management ------------ #

    def upsert_investor(self, profile: InvestorProfile) -> None:
        self._investors[profile.id] = profile

    def get_investor(self, investor_id: str) -> Optional[InvestorProfile]:
        return self._investors.get(investor_id)

    def all_investors(self) -> List[InvestorProfile]:
        return list(self._investors.values())

    # ------------ Recommendation APIs ------------ #

    def recommend_similar_investors(
        self,
        investor_id: str,
        *,
        min_similarity: float = 0.4,
        limit: int = 20,
    ) -> List[Tuple[InvestorProfile, float]]:
        """
        Given one investor, find others in the catalog that look like them.
        """

        target = self.get_investor(investor_id)
        if target is None:
            raise ValueError(f"Unknown investor_id: {investor_id}")

        results: List[Tuple[InvestorProfile, float]] = []
        for other in self._investors.values():
            if other.id == target.id:
                continue
            score = investor_to_investor_similarity(target, other)
            if score >= min_similarity:
                results.append((other, score))

        results.sort(key=lambda x: x[1], reverse=True)
        return results[:limit]

    def recommend_investors_for_company(
        self,
        company: CompanyContext,
        *,
        min_fit_score: float = 0.35,
        limit: int = 50,
    ) -> List[Tuple[InvestorProfile, float]]:
        """
        Given a company, rank all investors by fit and return the best ones.
        """

        ranked: List[Tuple[InvestorProfile, float]] = []
        for investor in self._investors.values():
            fit = investor_fit_for_company(investor, company)
            if fit >= min_fit_score:
                ranked.append((investor, fit))

        ranked.sort(key=lambda x: x[1], reverse=True)
        return ranked[:limit]

    def recommend_from_anchor_investor_for_company(
        self,
        anchor_investor_id: str,
        company: CompanyContext,
        *,
        min_total_score: float = 0.4,
        limit: int = 30,
    ) -> List[Tuple[InvestorProfile, float]]:
        """
        Your *exact* use case:
        - Company already has Investor A (anchor investor)
        - You want other investors who:
            a) are similar to Investor A
            b) also fit the company

        We combine both scores into a single ranking.
        """

        anchor = self.get_investor(anchor_investor_id)
        if anchor is None:
            raise ValueError(f"Unknown anchor investor: {anchor_investor_id}")

        results: List[Tuple[InvestorProfile, float]] = []
        for other in self._investors.values():
            if other.id == anchor.id:
                continue

            similarity = investor_to_investor_similarity(anchor, other)
            fit = investor_fit_for_company(other, company)

            # Combine them; tune weights however you like
            combined = 0.6 * similarity + 0.4 * fit

            if combined >= min_total_score:
                results.append((other, combined))

        results.sort(key=lambda x: x[1], reverse=True)
        return results[:limit]

    def discover_and_recommend_external_investors(
        self,
        anchor_investor_id: str,
        company: Optional[CompanyContext] = None,
        *,
        min_similarity: float = 0.4,
        limit: int = 20,
    ) -> List[Tuple[InvestorProfile, float, str]]:
        """
        Discover NEW investors from external sources who are similar to the anchor investor.
        Returns list of (profile, score, source) where source indicates it's external.
        
        This is the key method for finding investors "outside the org"!
        """
        if not self.enable_external_discovery:
            return []

        anchor = self.get_investor(anchor_investor_id)
        if anchor is None:
            raise ValueError(f"Unknown anchor investor: {anchor_investor_id}")

        results: List[Tuple[InvestorProfile, float, str]] = []

        # Use anchor investor's sectors/stages/geos to search external sources
        search_sectors = anchor.sectors if anchor.sectors else set()
        search_stages = anchor.stages if anchor.stages else set()
        search_geos = anchor.geos if anchor.geos else set()

        # Discover investors from external sources
        discovered = self.enricher.discover_investors_by_criteria(
            sectors=search_sectors,
            stages=search_stages,
            geos=search_geos,
            limit=limit * 2,  # Get more, we'll filter
        )

        # Score each discovered investor
        for external_profile in discovered:
            # Skip if we already have this investor in our catalog
            if external_profile.id in self._investors:
                continue

            # Calculate similarity to anchor
            similarity = investor_to_investor_similarity(anchor, external_profile)
            
            # If company provided, also check fit
            if company:
                fit = investor_fit_for_company(external_profile, company)
                # Combine scores (weighted toward similarity for discovery)
                combined = 0.7 * similarity + 0.3 * fit
                if combined >= min_similarity:
                    results.append((external_profile, combined, "external_discovery"))
            else:
                if similarity >= min_similarity:
                    results.append((external_profile, similarity, "external_discovery"))

        # Sort by score
        results.sort(key=lambda x: x[1], reverse=True)
        return results[:limit]

