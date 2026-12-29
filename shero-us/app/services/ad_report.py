"""Meta ads by campaign: what Meta says each campaign did, next to what it
brought us, for the same dates.

Meta's side (ad_spend): spend, and the chats its ads started ("messaging
conversations started", Ads Manager's Results for a WhatsApp campaign) or the
lead forms filled. Our side: the people who first messaged in the dates,
each matched to its campaign by the ad id their first message carried, and
how many of them have paid (whenever) and what they paid.

The two never quite agree, and the table says why rather than hiding it:
Meta counts a conversation for any chat an ad starts within 7 days of a
click, also from someone who messaged us before, and a person can start more
than one; a lead is counted once, on the day they first wrote. Leads whose ad
is not in this business's campaigns, or who came without an ad, get their own
rows, so every lead in the dates is in exactly one row and the rows add up to
the Leads card.

Used by the SMO US and SMO India dashboards (services/metrics) and the SFT
Overview (sft/admin), and the Download report's "Meta campaigns" rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.services import ad_spend

# Rows that are not a campaign of this business.
OTHER_CAMPAIGN = "Ads of campaigns not counted here"
AD_NOT_FOUND = "Meta ad not found in the ad account"
NO_AD_ID = "Meta ad, ad not known"
UPLOADED = "Ad lead forms, uploaded"
NO_AD = "Not from an ad (typed the number, shared link)"


@dataclass
class Lead:
    """One lead, as the table needs it."""
    ad_id: str | None
    from_ad: bool               # came from a Meta ad (Came from = Meta Ad)
    paid: bool = False          # has a real payment (whenever)
    revenue: Decimal = Decimal("0")
    uploaded: bool = False      # added from a lead-form sheet (SFT uploads)


@dataclass
class Row:
    name: str
    campaign: bool              # one of this business's campaigns (has spend)
    spend: Decimal | None = None
    conversations: int | None = None
    form_leads: int | None = None
    leads: int = 0
    paid: int = 0
    revenue: Decimal = Decimal("0")
    note: str = ""

    @property
    def per_lead(self) -> Decimal | None:
        return self.spend / self.leads if self.spend is not None and self.leads else None

    @property
    def results(self) -> int | None:
        """Meta's own Results: chats its ads started plus lead forms filled."""
        if self.conversations is None:
            return None
        return self.conversations + (self.form_leads or 0)

    @property
    def per_result(self) -> Decimal | None:
        """Ads Manager's Cost per result."""
        return self.spend / self.results if self.spend is not None and self.results else None

    @property
    def per_paid(self) -> Decimal | None:
        return self.spend / self.paid if self.spend is not None and self.paid else None


@dataclass
class Table:
    rows: list[Row] = field(default_factory=list)
    total: Row = field(default_factory=lambda: Row("All leads", False))
    ad_total: Row = field(default_factory=lambda: Row("From Meta ads (every row but the last)", True))
    as_of: datetime | None = None
    settling: bool = False
    has_forms: bool = False
    # Meta's ad list could not be read (and none was kept): no lead could be
    # matched to its campaign, so "from our campaigns" is not known.
    ad_map_missing: bool = False

    @property
    def as_of_text(self) -> str:
        """When Meta was asked, in the business's report time ("10:42 AM")."""
        if self.as_of is None:
            return ""
        return self.as_of.astimezone(ZoneInfo(settings.report_timezone)).strftime("%I:%M %p").lstrip("0")

    @property
    def own(self) -> list[Row]:
        """This business's own campaigns, largest spend first."""
        return [r for r in self.rows if r.campaign]

    @property
    def unmatched(self) -> int:
        """Meta leads in the CPL card's count that no one campaign can claim."""
        return self.ad_total.leads - sum(r.leads for r in self.own)

    @property
    def gap(self) -> int | None:
        """Meta's conversations minus our new leads from its campaigns."""
        if self.ad_total.conversations is None:
            return None
        return self.ad_total.conversations - self.ad_total.leads


def row_of(lead: Lead, ad_map: dict[str, str], own) -> tuple[str, str]:
    """The table row a lead belongs in and its note: one of this business's
    campaigns (`own`), or one of the rows that are not a campaign of ours."""
    campaign = ad_map.get(lead.ad_id or "") if lead.ad_id else None
    if campaign is not None:
        return (campaign, "") if campaign in own else (OTHER_CAMPAIGN, "their spend is another business's")
    if lead.ad_id:
        return AD_NOT_FOUND, "an ad from before, or another account"
    if lead.uploaded:
        return UPLOADED, "added from lead-form sheets"
    if lead.from_ad:
        return NO_AD_ID, "the first message carried no ad id"
    return NO_AD, ""


def shares_the_spend(row: str) -> bool:
    """Whether a row's leads are ones this business's ad spend paid for. Left
    out: "not from an ad", and a campaign whose spend is another business's
    (owner, 14 Dec 2026: each dashboard counts only its own campaigns, so
    their leads cannot share this spend)."""
    return row not in (NO_AD, OTHER_CAMPAIGN)


def build(ads: ad_spend.Spend, ad_map: dict[str, str], leads: list[Lead]) -> Table:
    """The table for one business: `ads` is its spend for the dates (its own
    campaigns), `ad_map` every ad in the account as its campaign's name."""
    own = {c.name: Row(c.name, True, c.spend, c.conversations, c.form_leads) for c in ads.rows}
    extra: dict[str, Row] = {}

    for lead in leads:
        name, note = row_of(lead, ad_map, own)
        row = own.get(name) or extra.setdefault(name, Row(name, False, note=note))
        row.leads += 1
        row.paid += int(lead.paid)
        row.revenue += lead.revenue if lead.paid else Decimal("0")

    order = [OTHER_CAMPAIGN, AD_NOT_FOUND, NO_AD_ID, UPLOADED, NO_AD]
    table = Table(rows=list(own.values()) + [extra[n] for n in order if n in extra],
                  as_of=ads.as_of, settling=ads.settling,
                  has_forms=any(c.form_leads for c in ads.rows))
    ad_total = table.ad_total
    ad_total.spend, ad_total.conversations, ad_total.form_leads = (
        ads.total, sum(c.conversations for c in ads.rows), sum(c.form_leads for c in ads.rows))
    # The leads this business's ads brought: the cost-per-lead cards divide by
    # this same number.
    for row in table.rows:
        if not shares_the_spend(row.name):
            continue
        ad_total.leads += row.leads
        ad_total.paid += row.paid
        ad_total.revenue += row.revenue
    for row in table.rows:
        table.total.leads += row.leads
        table.total.paid += row.paid
        table.total.revenue += row.revenue
    table.total.spend = ads.total
    return table
