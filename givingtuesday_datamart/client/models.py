"""
Return-type dataclasses for the gt_datamart client.

All frozen so consumers can rely on hashability + immutability. Field-level
nullability mirrors the underlying Postgres column nullability, except where
the source-side TEXT staging is cast at query time (in which case the cast
itself can produce ``None`` for empty strings).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


def combine_dba(*lines: str | None) -> str | None:
    """Join the filing's DBA lines without treating business line 2 as DBA."""
    return " ".join(line.strip() for line in lines if line and line.strip()) or None


@dataclass(frozen=True, kw_only=True)
class NamedIdentity:
    """Serialized name aliases shared by client identity results."""

    businessname1: str | None = field(init=False)
    businessname2: str | None = field(init=False)
    dba_name: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "businessname1", self.name)
        object.__setattr__(self, "businessname2", self.name_secondary)
        if hasattr(self, "dba_1"):
            object.__setattr__(self, "dba_name", combine_dba(self.dba_1, self.dba_2))


@dataclass(frozen=True)
class FunderIdentity:
    """One current funder identity, keyed by normalized EIN."""

    ein: str
    businessname1: str | None
    businessname2: str | None
    dba_name: str | None


@dataclass(frozen=True)
class FunderProfile(FunderIdentity):
    """Current GT funder metadata, with source timestamps and optional filing text.

    PF names win over regular 990 names. PF DBA is absent; website/text
    come from the nonprofit surface when available. Unknown EINs retain
    their EIN with null metadata and both presence flags false.
    """

    website: str | None
    city: str | None
    state: str | None
    country: str | None
    latest_taxyear: int | None
    source_built_at: datetime | None
    source_form: str | None
    filing_text: str | None
    text_built_at: datetime | None
    has_nonprofit_record: bool
    has_funder_record: bool
    source_ref: str = "givingtuesday_datamart.public.nonprofit_canonical/funder_canonical/nonprofit_text"


@dataclass(frozen=True)
class FunderPortfolioMetrics:
    """Source-wide grant dollars and identifiable recipient counts, with an optional scope.

    Source-wide metrics use all available tax years. Scoped metrics can use a
    recipient set and year bounds. Amounts are reported grant dollars from
    unioned_grants, never a recipient's aggregate contributions. A funder
    without source grant rows has unknown totals, rather than zero funding.
    """

    ein: str
    total_portfolio_count: int | None
    total_portfolio_amount: int | None
    scoped_recipient_count: int | None
    scoped_grant_amount: int | None
    grant_count: int
    unidentified_recipient_grant_count: int
    first_taxyear: int | None
    last_taxyear: int | None
    scope_min_taxyear: int | None
    scope_max_taxyear: int | None
    unidentified_recipient_grant_amount: int | None = None
    source_ref: str = "givingtuesday_datamart.public.unioned_grants"


@dataclass(frozen=True)
class NonprofitHit(NamedIdentity):
    """Result of an FTS search over ``public.nonprofit_text``.

    ``unique_text`` is the full deduped text for the EIN (already collapsed
    at canonical-build time). Included on the hit so consumers can build
    EIN→text maps without a second round-trip.
    """

    ein: str
    name: str | None
    name_secondary: str | None
    city: str | None
    state: str | None
    rank: float
    unique_text: str | None


@dataclass(frozen=True)
class IdentityHit(NamedIdentity):
    """One ranked hit from ``GtDatamartClient.search_identity``.

    ``org_type`` is ``"nonprofit"`` (990 filers, ``nonprofit_canonical``) or
    ``"funder"`` (990-PF filers, ``funder_canonical``) depending on which
    search arm produced the hit.

    ``signal`` names the strongest signal that matched for this EIN:
    ``"ein"`` > ``"url_exact"`` > ``"url_prefix"`` > ``"name"``. ``rank`` is
    the fixed numeric tier behind that ordering.

    All four signals are identity evidence, which is what makes ``signal``
    usable as an auto-accept gate (``"ein"`` and ``"url_exact"`` are
    effectively exact matches; ``"name"`` is a substring hit that still needs
    a similarity check). Narrative/topical matching is deliberately not part
    of this type — see ``GtDatamartClient.search_identity``.
    """

    ein: str
    name: str | None
    name_secondary: str | None
    city: str | None
    state: str | None
    latest_taxyear: int | None
    org_type: str
    rank: float
    signal: str


@dataclass(frozen=True)
class IdentityQuery:
    """One row of input to ``GtDatamartClient.search_identity_bulk``.

    ``key`` is the caller's own row identifier (portfolio row id, source
    system id, whatever). It's echoed back as the result-dict key and never
    interpreted — it exists so callers don't have to reconstruct which hit
    belongs to which input row. Keys must be unique within a batch.

    The signal fields carry the same semantics (and the same normalization
    and validation) as the corresponding ``search_identity`` arguments.
    """

    key: str
    name: str | None = None
    url: str | None = None
    ein: str | None = None


@dataclass(frozen=True)
class CanonicalIdentity(NamedIdentity):
    """One identity row streamed by ``GtDatamartClient.iter_identity_universe``.

    The local-matching escape hatch: name matching can't be pushed into
    Postgres efficiently (``ILIKE '%x%'`` is unindexable, so every name is a
    full scan), so name-heavy workloads pull the universe once and match in
    process. Deliberately not a ``IdentityHit`` — there's no rank or signal,
    because nothing has been matched yet.
    """

    ein: str
    name: str | None
    name_secondary: str | None
    dba_1: str | None
    dba_2: str | None
    domain: str | None
    city: str | None
    state: str | None
    latest_taxyear: int | None
    org_type: str


@dataclass(frozen=True)
class Nonprofit(NamedIdentity):
    """One row from ``public.nonprofit_canonical`` (DISTINCT ON winner per
    EIN, latest taxyear → taxperend → ingested_at), enriched with
    ``unique_text`` from ``public.nonprofit_text`` when present.
    """

    ein: str
    name: str | None
    name_secondary: str | None
    dba_1: str | None
    dba_2: str | None
    care_of: str | None
    addr_line_1: str | None
    addr_line_2: str | None
    city: str | None
    state: str | None
    zip: str | None
    addr_country: str | None
    website: str | None
    formation_year: str | None
    latest_taxyear: str | None
    latest_taxperend: str | None
    unique_text: str | None
    source_run_id: str | None
    source_version: str | None


@dataclass(frozen=True)
class BasicFieldsRow(NamedIdentity):
    """One row of multi-year IRS 990 basic fields for an EIN.

    Sourced from the all-TEXT ``public.basic_fields`` staging table; numeric
    columns are cast at query time via ``NULLIF(col, '')::int|::bigint``.
    ``government_grants`` is the raw government grants line (990 Part VIII
    line 1e), NULL when blank. ``total_cash_contributions_no_gov`` coalesces
    ``governgrants`` to 0 (TEXT staging often carries empty string instead
    of NULL), so it equals ``total_cash_contributions`` when the line is
    blank.

    ``grants_to_domestic_orgs`` is what the filer paid out in grants to
    domestic organizations and governments (990 Part IX line 1, column A),
    NULL when the line is blank. ``total_functional_expenses`` is Part IX
    line 25, column A. Their ratio says how much of a filer's spending is
    regranting. Grants to individuals (line 2) and foreign grants (line 3)
    are not in the first figure. Both default to ``None`` so rows built
    without them keep working.
    """

    ein: str
    name: str | None
    name_secondary: str | None
    taxyear: int | None
    addr_line_1: str | None
    addr_line_2: str | None
    city: str | None
    state: str | None
    zip: str | None
    website: str | None
    total_revenue_current_year: int | None
    total_cash_contributions: int | None
    government_grants: int | None
    total_cash_contributions_no_gov: int | None
    grants_to_domestic_orgs: int | None = None
    total_functional_expenses: int | None = None


@dataclass(frozen=True)
class Grant:
    """One row from ``public.unioned_grants`` (PF Schedule I + 990 Schedule I,
    matched and post-processed; columns are typed at table-build time).
    """

    granter_ein: str | None
    granter_name: str | None
    granter_name2: str | None
    filesha256: str | None
    url: str | None
    taxyear: int | None
    taxperbegin: datetime | None
    taxperend: datetime | None
    grantee_ein: str | None
    grantee_person_name: str | None
    grantee_organization_name1: str | None
    grantee_organization_name2: str | None
    grantee_address1: str | None
    grantee_address2: str | None
    grantee_city: str | None
    grantee_state: str | None
    grantee_zip: str | None
    grant_amount: int | None
    grant_purpose: str | None
    grant_status: str | None
    grant_relationship: str | None

    granter_businessname1: str | None = field(init=False)
    granter_businessname2: str | None = field(init=False)
    granter_dba_name: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "granter_businessname1", self.granter_name)
        object.__setattr__(self, "granter_businessname2", self.granter_name2)


@dataclass(frozen=True)
class GrantSummary:
    """Per-(EIN, taxyear) aggregate over ``public.unioned_grants``.

    Returned by ``GtDatamartClient.get_grant_summaries``. Granter records carry
    current canonical identities keyed by EIN, so consumers
    that just need yearly totals + funder rollups can skip the per-row pull.
    """

    ein: str
    taxyear: int | None
    total_grant_amount: float | None
    grant_count: int
    granters: list[FunderIdentity]
