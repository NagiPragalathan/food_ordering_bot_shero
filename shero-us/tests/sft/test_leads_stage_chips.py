"""The Leads tab's stage chips and the Overview funnel give one figure: counted
as "Reached" a chip shows the funnel's own number for the same dates and opens
the same leads, and inside a funnel drill no chip drops the drill."""

from __future__ import annotations

import html as htmllib
import re

import pytest

from app.sft import content as c
from tests.sft.test_admin import admin  # noqa: F401  (the signed-in admin client)
from tests.sft.test_count_by import funnel, skipped_questions, two_leads  # noqa: F401


def chips(page: str) -> dict[str, tuple[int, str]]:
    """Each stage chip: (its count, its link)."""
    block = page.split("data-sft-stage-chips", 1)[1].split("</div>", 1)[0]
    return {name.strip(): (int(n), htmllib.unescape(href)) for href, name, n in re.findall(
        r'<a href="([^"]+)"[^>]*>\s*([^<]+?)\s*<span class="tabular-nums opacity-70">(\d+)</span>',
        block)}


def test_chips_count_sitting_at_now_by_default(admin, skipped_questions):  # noqa: F811
    page = admin.get("/admin/sft?tab=leads").text
    assert re.search(r'aria-current="page"[^>]*>Sitting at now</a>', page)
    got = chips(page)
    assert got[c.STAGES[c.QUESTIONS]][0] == 1 and got[c.STAGES[c.BROCHURE_SENT]][0] == 0


@pytest.mark.parametrize("by", ["converted", "lead"])
def test_reached_chips_equal_the_overview_funnel(admin, skipped_questions, by):  # noqa: F811
    steps = funnel(admin.get(f"/admin/sft?tab=overview&range=7&by={by}").text)
    page = admin.get(f"/admin/sft?tab=leads&range=7&by={by}&at=reached").text
    assert re.search(r'aria-current="page"[^>]*>Reached \(as the funnel\)</a>', page)
    got = chips(page)
    for stage in c.FUNNEL:
        assert got[c.STAGES[stage]][0] == steps[c.STAGES[stage]], stage
    # A chip opens exactly the leads it counted.
    count, href = got[c.STAGES[c.QUESTIONS]]
    assert "reached=questions" in href and "range=7" in href
    # Lead came in is the Leads tab's default, so only Converted is spelled out.
    assert ("by=converted" in href) == (by == "converted")
    listed = admin.get(href.split("?", 1)[1].join(["/admin/sft?", ""])).text
    assert "Asker" in listed and "Straight Payer" in listed and count == 2


def test_no_chip_drops_a_funnel_drill(admin, two_leads):  # noqa: F811
    # Opened from the Overview funnel's Questions bar (by conversion, 7 days).
    page = admin.get("/admin/sft?tab=leads&range=7&by=converted&reached=questions").text
    assert "Late Payer" in page and "Fresh Lead" not in page
    got = chips(page)
    for name, (_, href) in got.items():
        if name != "All":
            assert "reached=" in href and "range=7" in href and "by=converted" in href, name
    # The highlighted chip is the drill's own stage, with the drill's count.
    assert got[c.STAGES[c.QUESTIONS]][0] == 1
    assert re.search(r'bg-stone-900 text-white">\s*Questions', page)
