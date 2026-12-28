"""A Pay link sent without its /pay (28 Dec 2026: S&S's links went out as
india.shero.in/sns/SNS-...) still reaches the pay page; nothing else changes."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_an_order_number_after_the_business_path_goes_to_its_pay_page():
    c = TestClient(app, follow_redirects=False)
    for path, to in (("/sns/SNS-261228-FB31M", "/sns/pay/SNS-261228-FB31M"),
                     ("/dst/DST-261228-AB12C", "/dst/pay/DST-261228-AB12C"),
                     ("/SHO-261228-AB12C", "/pay/SHO-261228-AB12C"),
                     ("/SHO-261208-HY1WN-T1", "/pay/SHO-261208-HY1WN-T1")):
        r = c.get(path)
        assert r.status_code == 307, path
        # Relative, so it stays under the business's own path.
        assert r.headers["location"] == "pay/" + path.rsplit("/", 1)[1]
        assert (path.rsplit("/", 1)[0] + "/" + r.headers["location"]) == to


def test_anything_else_is_still_not_found():
    c = TestClient(app, follow_redirects=False)
    for path in ("/sns/hello", "/not-an-order", "/sns/SNS-26122-FB31M", "/favicon.ico"):
        assert c.get(path).status_code == 404, path
    assert c.get("/").status_code == 200
