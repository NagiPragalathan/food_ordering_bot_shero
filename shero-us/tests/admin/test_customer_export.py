"""Customers -> Download CSV (services/customer_export.py): everyone the
page's search and filters list, laid out to be read by someone else."""

from __future__ import annotations

import csv
import io

from tests.admin.test_dashboard_range import admin  # noqa: F401  (signed-in client)
from tests.admin.test_repeat_orders import people  # noqa: F401
from app.services.customer_export import COLUMNS


def _rows(response) -> list[list[str]]:
    assert response.status_code == 200
    assert response.text.startswith("\ufeff")            # Excel reads names as they are
    assert "customers-" in response.headers["content-disposition"]
    return list(csv.reader(io.StringIO(response.text.lstrip("\ufeff"))))


async def test_the_download_lists_everyone_with_their_orders(admin, people):  # noqa: F811
    rows = _rows(admin.get("/admin/customers/export.csv"))
    assert rows[0] == list(COLUMNS)
    by_number = {r[1]: dict(zip(COLUMNS, r)) for r in rows[1:]}
    rekha = by_number["+17325557001"]
    assert rekha["Name"] == "Rekha Iyer"
    assert (rekha["Paid orders"], rekha["Repeat orders"], rekha["Unpaid orders"]) == ("3", "2", "1")
    assert rekha["Total paid"] == "30.00" and len(rekha["Last paid order"]) == 16
    tia = by_number["+17325557003"]
    assert tia["Name"] == "Tia Fernandes" and tia["Paid orders"] == "0" and tia["Total paid"] == ""


async def test_the_download_follows_the_search_and_filters(admin, people):  # noqa: F811
    rows = _rows(admin.get("/admin/customers/export.csv?activity=repeat"))
    assert [r[0] for r in rows[1:]] == ["Rekha Iyer"]
    rows = _rows(admin.get("/admin/customers/export.csv?q=Sam"))
    assert [r[0] for r in rows[1:]] == ["Sam Cole"]


async def test_the_page_links_the_download_with_its_filters(admin, people):  # noqa: F811
    page = admin.get("/admin/customers?activity=repeat").text
    assert "data-customers-export" in page
    assert "/admin/customers/export.csv?activity=repeat" in page
