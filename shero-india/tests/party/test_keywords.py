"""Party keywords, each with its match like SMO's trigger keywords (owner,
21 Dec 2026): Exact message, Contains the word, Starts with."""

from __future__ import annotations

import pytest

from app.party import config, router
from tests.party.conftest import event
from tests.party.test_admin import PAGE, _settings_form


def _cfg(**matches) -> config.PartyConfig:
    words = {"party_order": "party order", "catering": "catering", "party": "party"}
    return config.PartyConfig.model_validate({
        "keywords": list(words.values()),
        "keyword_match": {words[k]: v for k, v in matches.items()}})


@pytest.mark.parametrize("said, exact, contains, starts", [
    ("Party Order", True, True, True),
    ("party order!", True, True, True),
    ("party order for 50 people", False, True, True),
    ("I want a party order", False, True, False),
    ("reorder party orders", False, False, False),
])
def test_each_keyword_matches_its_own_way(said, exact, contains, starts):
    for how, expected in (("exact", exact), ("contains", contains), ("starts", starts)):
        cfg = config.PartyConfig.model_validate({
            "keywords": ["party order"], "keyword_match": {"party order": how}})
        assert cfg.has_keyword(said) is expected, (how, said)


def test_keywords_saved_before_still_match_anywhere():
    cfg = config.PartyConfig.model_validate({"keywords": ["party order", "catering"]})
    assert cfg.keyword_rows == [("party order", "contains"), ("catering", "contains")]
    assert cfg.keyword_match == {}
    assert cfg.has_keyword("need catering on Sunday") and not cfg.has_keyword("cater")


def test_a_match_that_is_not_known_is_dropped():
    cfg = config.PartyConfig.model_validate({
        "keywords": ["catering"], "keyword_match": {"Catering!": "exact", "x": "sometimes"}})
    assert cfg.keyword_match == {"catering": "exact"}


async def test_settings_save_each_keyword_with_its_match(session, cfg, client):
    page = client.get(f"{PAGE}?tab=settings").text
    assert "data-kw-editor" in page and "Contains the word" in page and "Add keyword" in page
    form = _settings_form(cfg, keywords=None)
    form.update({"keyword": ["Party Order", "catering", "party for", ""],
                 "match": ["exact", "contains", "starts", "contains"]})
    client.post(f"{PAGE}/settings", data=form)
    saved = await config.load(session, fresh=True)
    assert saved.keyword_rows == [("Party Order", "exact"), ("catering", "contains"),
                                  ("party for", "starts")]
    page = client.get(f"{PAGE}?tab=settings").text
    assert 'value="party for"' in page and '<option value="starts" selected>' in page


async def test_a_short_or_food_keyword_is_still_refused(session, cfg, client):
    for word in ("hi", "Order Food"):
        form = _settings_form(cfg, keywords=None, mode="live")
        form.update({"keyword": ["party order", word], "match": ["exact", "exact"]})
        client.post(f"{PAGE}/settings", data=form)
        saved = await config.load(session, fresh=True)
        assert saved.mode != "live" and word not in saved.keywords, word


async def test_an_exact_keyword_only_starts_it_on_its_own(session, cfg, rec):
    await config.save(session, {**cfg.model_dump(), "keywords": ["party order"],
                                "keyword_match": {"party order": "exact"}}, "test@shero")
    assert await router.route(session, event("party order for my son's birthday")) is None
    assert (await router.route(session, event("Party Order")))["reason"] == "party: welcome"


async def test_smo_india_reads_the_keywords_only_while_live(session, cfg, client):
    """india.shero.in/dst/party/keywords.json: SMO India (shero-us) stays out
    of these. In Test nothing is listed (SMO India answers as before)."""
    assert client.get("/dst/party/keywords.json").json() == {"live": False, "keywords": []}
    await config.save(session, {**cfg.model_dump(), "mode": "live", "keywords": ["party order", "catering"],
                                "keyword_match": {"party order": "exact"}}, "test@shero")
    assert client.get("/dst/party/keywords.json").json() == {"live": True, "keywords": [
        {"keyword": "party order", "match": "exact"}, {"keyword": "catering", "match": "contains"}]}
