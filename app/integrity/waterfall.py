"""The retraction waterfall — docs/06 §2.

Checks three sources for every matched reference and NEVER short-circuits on the
first hit, because disagreement between sources is a product feature rather than
noise to be resolved away:

    STEP 1  local RW mirror   authoritative, 0 credits, ~1 ms
    STEP 2  OpenAlex          is_retracted
    STEP 3  Crossref          update-to[]

Sync lag is real and asymmetric (docs/06 §"Why run all three"): Retraction Watch
indexes some retractions before Crossref, publishers deposit others to Crossref
first, and OpenAlex derives from both and lags both. Telling a researcher
"Retraction Watch says retracted; Crossref has no notice" is more useful and more
honest than a bare red flag, and it costs almost nothing — step 1 is local, step 2
is usually already fetched during matching, step 3 is free.

----------------------------------------------------------------------------
TWO SPEC CONFLICTS RESOLVED HERE, both documented rather than silently decided
----------------------------------------------------------------------------

(1) docs/06 §1 describes a SIX-state verdict model; DECISIONS.md A2 specifies
    SEVEN, adding NOT_APPLICABLE. DECISIONS.md declares itself the single source
    of truth, so seven wins. This module never emits NOT_APPLICABLE itself —
    reference TYPE is not a retraction question — but it does not collapse the
    distinction either.

(2) THE REINSTATEMENT EDGE CASE, where docs/06 contradicts itself.

    §2 STEP 1 says a Reinstatement more recent than the retraction means NOT
    retracted. §2 RESOLUTION says any source positive means RETRACTED, and that
    disagreement should fail safe to RETRACTED.

    Those collide precisely when our authoritative mirror records a Reinstatement
    and a lagging upstream still reports is_retracted. Following RESOLUTION
    literally would report a reinstated paper as retracted — exactly the false
    positive that handling Reinstatement at all exists to prevent, and on a paper
    whose retraction was itself withdrawn.

    Resolution adopted: an explicit Reinstatement as the latest notice in our own
    mirror DOWNGRADES a conflicting upstream positive to CONCERN rather than
    RETRACTED, with the disagreement recorded and surfaced. Reasoning:

      * DECISIONS.md A7 makes our mirror the system of record.
      * docs/06 itself states OpenAlex lags both other sources, so its flag is
        the stale datum here, not the fresh one.
      * A Reinstatement is NEWER information than the retraction it withdraws.
      * CONCERN, not CLEAN: the user still needs to know this paper was retracted
        and reinstated and that some databases disagree. "Verify before citing"
        is the honest answer; "no issues found" would not be.

    Fail-safe still governs every other disagreement.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from app.clients.base import UpstreamError
from app.integrity.scoring import CLEAN, CONCERN, RETRACTED, UNVERIFIABLE
from app.matching.doi import normalise_doi

logger = logging.getLogger(__name__)

SOURCE_MIRROR = "retraction_watch"
SOURCE_OPENALEX = "openalex"
SOURCE_CROSSREF = "crossref"
SOURCE_EUROPE_PMC = "europe_pmc"
SOURCE_PUBMED = "pubmed"
SOURCE_SEMANTIC_SCHOLAR = "semantic_scholar"
SOURCE_OPENAIRE = "openaire"

# docs/06 §6 freshness thresholds.
MIRROR_FRESH_DAYS = 2
MIRROR_STALE_DAYS = 7

RETRACTING_NATURES = frozenset({"Retraction"})
CONCERNING_NATURES = frozenset({"Expression of concern"})
REINSTATING_NATURES = frozenset({"Reinstatement"})


@dataclass(frozen=True)
class SourceAnswer:
    """What one source said, kept verbatim.

    Three states are distinguishable, and the distinction matters:

        error is not None       we could not ask (upstream down)
        found is False          we asked; the source has no record of this paper
        found is True           we asked; `retracted` carries the answer

    Collapsing "could not ask" or "never heard of it" into "not retracted" is the
    exact mistake docs/06 §1 rule 2 forbids: CLEAN requires positive
    confirmation, not absence of evidence.
    """

    source: str
    found: bool | None = None
    retracted: bool | None = None
    concern: bool | None = None
    reinstated: bool | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @property
    def answered(self) -> bool:
        return self.error is None

    @property
    def says_retracted(self) -> bool:
        return self.answered and self.retracted is True

    @property
    def says_concern(self) -> bool:
        return self.answered and self.concern is True

    @property
    def says_clean(self) -> bool:
        """Positively asserts the paper exists and is not retracted."""
        return self.answered and self.found is True and self.retracted is False

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "found": self.found,
            "retracted": self.retracted,
        }
        if self.concern is not None:
            payload["concern"] = self.concern
        if self.reinstated is not None:
            payload["reinstated"] = self.reinstated
        if self.error:
            payload["error"] = self.error
        payload.update(self.detail)
        return payload


@dataclass(frozen=True)
class WaterfallResult:
    """The resolved verdict plus every source's unmodified answer."""

    verdict: str
    sources: dict[str, SourceAnswer]
    disagreement: bool
    found_anywhere: bool
    mirror_age_days: int | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def sources_consulted(self) -> int:
        return sum(1 for a in self.sources.values() if a.answered)

    @property
    def is_degraded(self) -> bool:
        """True when at least one source could not be reached.

        docs/03 §6: "a degraded answer, honestly labelled, always beats a
        confident wrong answer". The UI must say which sources were unavailable
        rather than presenting a two-source answer as a three-source one.
        """
        return any(not a.answered for a in self.sources.values())

    @property
    def mirror_is_stale(self) -> bool:
        """docs/06 §6: >7 days warrants an amber banner on the report."""
        return (self.mirror_age_days or 0) > MIRROR_STALE_DAYS

    def to_details_json(self) -> dict[str, Any]:
        """The `report_item.details_json` payload, shaped per docs/06 §2."""
        return {
            "sources": {name: a.to_json() for name, a in self.sources.items()},
            "disagreement": self.disagreement,
            "found_anywhere": self.found_anywhere,
            "sources_consulted": self.sources_consulted,
            "degraded": self.is_degraded,
            "mirror_age_days": self.mirror_age_days,
            "mirror_stale": self.mirror_is_stale,
            "notes": list(self.notes),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }


# ---------------------------------------------------------------------------
# Step 1 — the local mirror
# ---------------------------------------------------------------------------

def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def interpret_mirror_notices(notices: list[dict]) -> SourceAnswer:
    """Reduce our stored notices for one paper to a single answer.

    `notices` arrives newest-first from `retraction_repo.find_retractions_by_doi`.
    The LATEST notice decides current status, which is the same rule
    `recompute_is_retracted` and `trg_after_insert_retraction` apply — three
    implementations of one rule, so they are tested against each other.

    An empty list is a NEGATIVE, not an absence of evidence: this mirror holds
    all 72,399 Retraction Watch notices, so "no row here" is a meaningful
    statement about the retraction corpus. It says nothing about whether the
    paper EXISTS, which is why `found` is reported separately and why a clean
    mirror alone can never produce CLEAN.
    """
    if not notices:
        return SourceAnswer(
            source=SOURCE_MIRROR, found=False, retracted=False,
            concern=False, reinstated=False,
            detail={"notice_count": 0,
                    "note": "no notice in the local Retraction Watch mirror"},
        )

    latest = notices[0]
    nature = (latest.get("nature") or "").strip()

    return SourceAnswer(
        source=SOURCE_MIRROR,
        found=True,
        retracted=nature in RETRACTING_NATURES,
        concern=nature in CONCERNING_NATURES,
        reinstated=nature in REINSTATING_NATURES,
        detail={
            "notice_count": len(notices),
            "latest_nature": nature,
            "latest_date": (
                _as_date(latest.get("retraction_date")).isoformat()
                if _as_date(latest.get("retraction_date")) else None
            ),
            "notice_doi": latest.get("notice_doi"),
            "reasons": latest.get("reasons"),
            "all_natures": [n.get("nature") for n in notices],
        },
    )


# ---------------------------------------------------------------------------
# Step 2 — OpenAlex
# ---------------------------------------------------------------------------

def interpret_openalex(work: Any | None) -> SourceAnswer:
    """Map an OpenAlex Work (or its absence) to an answer.

    `work is None` means OpenAlex has no record — `found=False`, and critically
    `retracted=False` is NOT asserted, because a paper OpenAlex has never heard
    of tells us nothing about its retraction status.
    """
    if work is None:
        return SourceAnswer(
            source=SOURCE_OPENALEX, found=False, retracted=None,
            detail={"note": "no OpenAlex record for this DOI"},
        )

    detail: dict[str, Any] = {
        "openalex_id": work.openalex_id,
        "has_reference_data": work.has_reference_data,
        "reference_count": len(work.referenced_works),
    }
    # Secondary signal only: OpenAlex prefixes retracted titles with
    # "RETRACTED: " (data-inspection.md §10.4). A display convention, not a data
    # field, so it is recorded for the audit trail but never drives the verdict.
    if work.title_signals_retraction:
        detail["title_prefix_signals_retraction"] = True

    return SourceAnswer(
        source=SOURCE_OPENALEX,
        found=True,
        retracted=bool(work.is_retracted),
        detail=detail,
    )


# ---------------------------------------------------------------------------
# Step 3 — Crossref
# ---------------------------------------------------------------------------

def interpret_crossref(result: dict | None) -> SourceAnswer:
    """Map `CrossrefClient.check_retraction`'s record to an answer."""
    if result is None:
        return SourceAnswer(
            source=SOURCE_CROSSREF, found=False, retracted=None,
            detail={"note": "no Crossref record for this DOI"},
        )
    return SourceAnswer(
        source=SOURCE_CROSSREF,
        found=bool(result.get("found")),
        retracted=result.get("retracted"),
        concern=result.get("concern"),
        detail={"update_to": result.get("notices") or []},
    )


# ---------------------------------------------------------------------------
# Step 4 — Europe PMC
# ---------------------------------------------------------------------------

def interpret_europe_pmc(result: dict | None) -> SourceAnswer:
    if result is None or not result.get("found"):
        return SourceAnswer(
            source=SOURCE_EUROPE_PMC, found=False, retracted=None,
            detail={"note": "no Europe PMC record for this DOI"},
        )
    return SourceAnswer(
        source=SOURCE_EUROPE_PMC,
        found=True,
        retracted=result.get("retracted"),
        concern=result.get("concern"),
        detail={
            "pmid": result.get("pmid"),
            "notices": result.get("notices") or [],
            "pub_types": result.get("pub_types") or [],
        },
    )


# ---------------------------------------------------------------------------
# Step 5 — PubMed / NCBI E-utilities
# ---------------------------------------------------------------------------

def interpret_pubmed(result: dict | None) -> SourceAnswer:
    if result is None or not result.get("found"):
        return SourceAnswer(
            source=SOURCE_PUBMED, found=False, retracted=None,
            detail={"note": "no PubMed record for this DOI"},
        )
    return SourceAnswer(
        source=SOURCE_PUBMED,
        found=True,
        retracted=result.get("retracted"),
        concern=result.get("concern"),
        detail={
            "pmid": result.get("pmid"),
            "pub_types": result.get("pub_types") or [],
        },
    )


# ---------------------------------------------------------------------------
# Step 6 — Semantic Scholar
# ---------------------------------------------------------------------------

def interpret_semantic_scholar(paper: Any | None) -> SourceAnswer:
    if paper is None:
        return SourceAnswer(
            source=SOURCE_SEMANTIC_SCHOLAR, found=False, retracted=None,
            detail={"note": "no Semantic Scholar record for this DOI"},
        )
    title_str = (paper.title or "").strip()
    is_retracted = True if title_str.upper().startswith("RETRACTED:") else None
    return SourceAnswer(
        source=SOURCE_SEMANTIC_SCHOLAR,
        found=True,
        retracted=is_retracted,
        detail={
            "paper_id": paper.paper_id,
            "citations": paper.citation_count,
            "references": paper.reference_count,
        },
    )


# ---------------------------------------------------------------------------
# Step 7 — OpenAIRE
# ---------------------------------------------------------------------------

def interpret_openaire(pub: Any | None) -> SourceAnswer:
    if pub is None:
        return SourceAnswer(
            source=SOURCE_OPENAIRE, found=False, retracted=None,
            detail={"note": "no OpenAIRE record for this DOI"},
        )
    is_retracted = True if getattr(pub, "title_signals_retraction", False) else None
    return SourceAnswer(
        source=SOURCE_OPENAIRE,
        found=True,
        retracted=is_retracted,
        detail={
            "openaire_id": pub.openaire_id,
            "access_mode": pub.access_mode,
            "oa_color": pub.open_access_color,
            "grants": pub.project_grants,
        },
    )


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def resolve(
    answers: dict[str, SourceAnswer],
    *,
    mirror_age_days: int | None = None,
) -> WaterfallResult:
    """Combine per-source answers into one verdict, per docs/06 §2 RESOLUTION.

    Order of decisions, and why each comes where it does:

      1. Nothing found anywhere        -> UNVERIFIABLE. docs/06 §1 rule 2: CLEAN
                                         requires positive confirmation, and a
                                         paper nobody has heard of has none.
      2. Mirror says REINSTATED and an
         upstream disagrees            -> CONCERN. See the module docstring; this
                                         is the one documented deviation.
      3. Any source says retracted     -> RETRACTED.
      4. Any source says concern       -> CONCERN.
      5. Mirror says reinstated, no
         upstream conflict             -> CONCERN. A reinstated paper is not
                                         "no issues found"; the user should know
                                         its history before relying on it.
      6. At least one source positively
         confirms the paper exists and
         is not retracted              -> CLEAN.
      7. Otherwise                     -> UNVERIFIABLE. Reached when every source
                                         that answered said "never heard of it"
                                         while another errored — we genuinely do
                                         not know, so we do not reassure.
    """
    found_anywhere = any(a.found is True for a in answers.values())
    positive = [a.source for a in answers.values() if a.says_retracted]
    concerning = [a.source for a in answers.values() if a.says_concern]
    clean_assertions = [a.source for a in answers.values() if a.says_clean]

    mirror = answers.get(SOURCE_MIRROR)
    mirror_reinstated = bool(mirror and mirror.reinstated)

    # Disagreement is computed over sources that actually ANSWERED and that hold
    # a record. An upstream that has never heard of the paper is not disagreeing
    # with one that has — it simply has nothing to say.
    opinions = {
        a.source: a.retracted
        for a in answers.values()
        if a.answered and a.found is True and a.retracted is not None
    }
    disagreement = len(set(opinions.values())) > 1

    notes: list[str] = []
    for source, answer in answers.items():
        if not answer.answered:
            notes.append(f"{source} could not be reached: {answer.error}")

    # 1. Nothing found anywhere.
    if not found_anywhere:
        if disagreement:   # cannot happen, but keep the invariant explicit
            notes.append("disagreement recorded despite no source holding a record")
        notes.append("no source holds a record for this DOI")
        return WaterfallResult(
            verdict=UNVERIFIABLE, sources=answers, disagreement=disagreement,
            found_anywhere=False, mirror_age_days=mirror_age_days, notes=notes,
        )

    # 2. The documented Reinstatement deviation.
    if mirror_reinstated and positive:
        notes.append(
            "local mirror records a REINSTATEMENT as the latest notice while "
            f"{', '.join(positive)} still report(s) retracted. The mirror is our "
            "system of record (DECISIONS.md A7) and upstreams lag it, so this "
            "resolves to CONCERN rather than RETRACTED — reporting a reinstated "
            "paper as retracted would be a false positive on a paper whose "
            "retraction was withdrawn."
        )
        return WaterfallResult(
            verdict=CONCERN, sources=answers, disagreement=True,
            found_anywhere=True, mirror_age_days=mirror_age_days, notes=notes,
        )

    # 3. Any positive retraction wins.
    if positive:
        if disagreement:
            notes.append(
                f"sources disagree: {', '.join(positive)} report retracted. "
                "Failing safe to RETRACTED (docs/06 §2)."
            )
        return WaterfallResult(
            verdict=RETRACTED, sources=answers, disagreement=disagreement,
            found_anywhere=True, mirror_age_days=mirror_age_days, notes=notes,
        )

    # 4. Expression of concern.
    if concerning:
        notes.append(f"expression of concern reported by {', '.join(concerning)}")
        return WaterfallResult(
            verdict=CONCERN, sources=answers, disagreement=disagreement,
            found_anywhere=True, mirror_age_days=mirror_age_days, notes=notes,
        )

    # 5. Reinstated, with nothing contradicting it.
    if mirror_reinstated:
        notes.append(
            "this paper was retracted and subsequently REINSTATED. It is not "
            "currently retracted, but its history is material to a citing author."
        )
        return WaterfallResult(
            verdict=CONCERN, sources=answers, disagreement=disagreement,
            found_anywhere=True, mirror_age_days=mirror_age_days, notes=notes,
        )

    # 6. Positive confirmation of existence plus no retraction.
    if clean_assertions:
        return WaterfallResult(
            verdict=CLEAN, sources=answers, disagreement=disagreement,
            found_anywhere=True, mirror_age_days=mirror_age_days, notes=notes,
        )

    # 7. We do not actually know.
    notes.append(
        "no source positively confirmed this paper exists and is not retracted"
    )
    return WaterfallResult(
        verdict=UNVERIFIABLE, sources=answers, disagreement=disagreement,
        found_anywhere=found_anywhere, mirror_age_days=mirror_age_days, notes=notes,
    )


# ---------------------------------------------------------------------------
# The orchestrator
# ---------------------------------------------------------------------------

def _serialize_source_answers(answers: dict[str, SourceAnswer]) -> str:
    payload = {}
    for src, a in answers.items():
        payload[src] = {
            "source": a.source,
            "found": a.found,
            "retracted": a.retracted,
            "concern": a.concern,
            "reinstated": a.reinstated,
            "detail": a.detail,
            "error": a.error,
        }
    return json.dumps(payload)


def _deserialize_source_answers(raw_json: str) -> dict[str, SourceAnswer]:
    payload = json.loads(raw_json)
    answers = {}
    for src, d in payload.items():
        answers[src] = SourceAnswer(
            source=d.get("source", src),
            found=d.get("found"),
            retracted=d.get("retracted"),
            concern=d.get("concern"),
            reinstated=d.get("reinstated"),
            detail=d.get("detail") or {},
            error=d.get("error"),
        )
    return answers


class RetractionWaterfall:
    """Runs all three sources and resolves a verdict.

    Clients are injected so tests never touch the network, and either upstream
    may be None — in which case the waterfall still runs on whatever remains and
    labels the result degraded. docs/03 §6: a degraded answer, honestly labelled,
    beats a confident wrong one.
    """

    def __init__(
        self,
        *,
        openalex_client=None,
        crossref_client=None,
        europe_pmc_client=None,
        pubmed_client=None,
        semantic_scholar_client=None,
        openaire_client=None,
        redis_client=None,
    ):
        self._openalex = openalex_client
        self._crossref = crossref_client
        self._europe_pmc = europe_pmc_client
        self._pubmed = pubmed_client
        self._semantic_scholar = semantic_scholar_client
        self._openaire = openaire_client
        self._redis = redis_client

    def _fetch_openalex(self, normalised: str, openalex_work: Any | None = None) -> SourceAnswer:
        if openalex_work is not None:
            return interpret_openalex(openalex_work)
        if self._openalex is None:
            return SourceAnswer(
                source=SOURCE_OPENALEX,
                error="not consulted (credit guard or client unavailable)",
            )
        try:
            return interpret_openalex(self._openalex.get_work_by_doi(normalised))
        except UpstreamError as exc:
            logger.warning("openalex unavailable for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_OPENALEX,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            logger.warning("openalex unexpected error for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_OPENALEX,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _fetch_crossref(self, normalised: str) -> SourceAnswer:
        if self._crossref is None:
            return SourceAnswer(
                source=SOURCE_CROSSREF,
                error="not consulted (credit guard or client unavailable)",
            )
        try:
            return interpret_crossref(self._crossref.check_retraction(normalised))
        except UpstreamError as exc:
            logger.warning("crossref unavailable for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_CROSSREF,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            logger.warning("crossref unexpected error for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_CROSSREF,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _fetch_europe_pmc(self, normalised: str) -> SourceAnswer:
        if self._europe_pmc is None:
            return SourceAnswer(
                source=SOURCE_EUROPE_PMC,
                error="not consulted (credit guard or client unavailable)",
            )
        try:
            return interpret_europe_pmc(self._europe_pmc.check_retraction(normalised))
        except UpstreamError as exc:
            logger.warning("europe_pmc unavailable for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_EUROPE_PMC,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            logger.warning("europe_pmc unexpected error for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_EUROPE_PMC,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _fetch_pubmed(self, normalised: str) -> SourceAnswer:
        if self._pubmed is None:
            return SourceAnswer(
                source=SOURCE_PUBMED,
                error="not consulted (credit guard or client unavailable)",
            )
        try:
            return interpret_pubmed(self._pubmed.check_retraction(normalised))
        except UpstreamError as exc:
            logger.warning("pubmed unavailable for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_PUBMED,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            logger.warning("pubmed unexpected error for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_PUBMED,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _fetch_semantic_scholar(self, normalised: str) -> SourceAnswer:
        if self._semantic_scholar is None:
            return SourceAnswer(
                source=SOURCE_SEMANTIC_SCHOLAR,
                error="not consulted (credit guard or client unavailable)",
            )
        try:
            return interpret_semantic_scholar(self._semantic_scholar.get_paper_by_doi(normalised))
        except UpstreamError as exc:
            logger.warning("semantic_scholar unavailable for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_SEMANTIC_SCHOLAR,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            logger.warning("semantic_scholar unexpected error for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_SEMANTIC_SCHOLAR,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _fetch_openaire(self, normalised: str) -> SourceAnswer:
        if self._openaire is None:
            return SourceAnswer(
                source=SOURCE_OPENAIRE,
                error="not consulted (credit guard or client unavailable)",
            )
        try:
            return interpret_openaire(self._openaire.search_by_doi(normalised))
        except UpstreamError as exc:
            logger.warning("openaire unavailable for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_OPENAIRE,
                error=f"{type(exc).__name__}: {exc}",
            )
        except Exception as exc:
            logger.warning("openaire unexpected error for %s: %s", normalised, exc)
            return SourceAnswer(
                source=SOURCE_OPENAIRE,
                error=f"{type(exc).__name__}: {exc}",
            )

    def check(
        self,
        doi: str | None,
        *,
        mirror_notices: list[dict] | None = None,
        openalex_work: Any | None = None,
        mirror_age_days: int | None = None,
        skip_upstreams: bool = False,
    ) -> WaterfallResult:
        """Check one DOI against all available sources."""
        normalised = normalise_doi(doi)
        answers: dict[str, SourceAnswer] = {}

        # STEP 1 — local mirror. Always runs, costs nothing, never skipped.
        answers[SOURCE_MIRROR] = interpret_mirror_notices(mirror_notices or [])

        if normalised is None:
            for src in (SOURCE_OPENALEX, SOURCE_CROSSREF, SOURCE_EUROPE_PMC, SOURCE_PUBMED, SOURCE_SEMANTIC_SCHOLAR, SOURCE_OPENAIRE):
                answers[src] = SourceAnswer(
                    source=src, found=False, retracted=None,
                    detail={"note": "no usable DOI to query"},
                )
            return resolve(answers, mirror_age_days=mirror_age_days)

        # In DEMO_MODE or when upstreams are explicitly skipped
        if skip_upstreams:
            answers[SOURCE_OPENALEX] = SourceAnswer(
                source=SOURCE_OPENALEX,
                error="not consulted (credit guard or client unavailable)",
            )
            answers[SOURCE_CROSSREF] = SourceAnswer(
                source=SOURCE_CROSSREF,
                error="not consulted (credit guard or client unavailable)",
            )
            if self._europe_pmc is not None:
                answers[SOURCE_EUROPE_PMC] = SourceAnswer(
                    source=SOURCE_EUROPE_PMC,
                    error="not consulted (credit guard or client unavailable)",
                )
            if self._pubmed is not None:
                answers[SOURCE_PUBMED] = SourceAnswer(
                    source=SOURCE_PUBMED,
                    error="not consulted (credit guard or client unavailable)",
                )
            if self._semantic_scholar is not None:
                answers[SOURCE_SEMANTIC_SCHOLAR] = SourceAnswer(
                    source=SOURCE_SEMANTIC_SCHOLAR,
                    error="not consulted (credit guard or client unavailable)",
                )
            if self._openaire is not None:
                answers[SOURCE_OPENAIRE] = SourceAnswer(
                    source=SOURCE_OPENAIRE,
                    error="not consulted (credit guard or client unavailable)",
                )
            return resolve(answers, mirror_age_days=mirror_age_days)

        # Check Redis cache for upstream results if available
        cache_key = f"ric:cache:waterfall_upstreams:{normalised}"
        if self._redis is not None:
            try:
                cached_bytes = self._redis.get(cache_key)
                if cached_bytes:
                    cached_answers = _deserialize_source_answers(
                        cached_bytes.decode("utf-8") if isinstance(cached_bytes, bytes) else cached_bytes
                    )
                    answers.update(cached_answers)
                    return resolve(answers, mirror_age_days=mirror_age_days)
            except Exception as exc:
                logger.debug("redis cache get failed for %s: %s", cache_key, exc)

        # Collect upstreams to execute
        tasks: dict[str, Any] = {}
        if openalex_work is not None or self._openalex is not None:
            tasks[SOURCE_OPENALEX] = lambda: self._fetch_openalex(normalised, openalex_work)
        if self._crossref is not None:
            tasks[SOURCE_CROSSREF] = lambda: self._fetch_crossref(normalised)
        if self._europe_pmc is not None:
            tasks[SOURCE_EUROPE_PMC] = lambda: self._fetch_europe_pmc(normalised)
        if self._pubmed is not None:
            tasks[SOURCE_PUBMED] = lambda: self._fetch_pubmed(normalised)
        if self._semantic_scholar is not None:
            tasks[SOURCE_SEMANTIC_SCHOLAR] = lambda: self._fetch_semantic_scholar(normalised)
        if self._openaire is not None:
            tasks[SOURCE_OPENAIRE] = lambda: self._fetch_openaire(normalised)

        if len(tasks) <= 1:
            for src, fn in tasks.items():
                answers[src] = fn()
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(tasks), 6)) as executor:
                futures = {executor.submit(fn): src for src, fn in tasks.items()}
                for fut in concurrent.futures.as_completed(futures):
                    src = futures[fut]
                    try:
                        ans = fut.result()
                        answers[src] = ans
                    except Exception as exc:
                        logger.warning("upstream %s crashed on %s: %s", src, normalised, exc)
                        answers[src] = SourceAnswer(
                            source=src,
                            error=f"{type(exc).__name__}: {exc}",
                        )

        # Cache upstream results in Redis if available
        if self._redis is not None:
            try:
                upstreams_to_cache = {
                    src: ans for src, ans in answers.items() if src != SOURCE_MIRROR
                }
                if any(a.answered for a in upstreams_to_cache.values()):
                    self._redis.setex(
                        cache_key,
                        43200,  # 12 hours TTL
                        _serialize_source_answers(upstreams_to_cache),
                    )
            except Exception as exc:
                logger.debug("redis cache set failed for %s: %s", cache_key, exc)

        return resolve(answers, mirror_age_days=mirror_age_days)


def mirror_age_days(last_successful_ingest: datetime | None) -> int | None:
    """Age of the Retraction Watch mirror, for the freshness banner.

    docs/06 §6 / docs/00 non-negotiable #5: a report generated against a stale
    snapshot is wrong in a way the user cannot detect unless we tell them.
    """
    if last_successful_ingest is None:
        return None
    reference = last_successful_ingest
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - reference
    return max(0, delta.days)
