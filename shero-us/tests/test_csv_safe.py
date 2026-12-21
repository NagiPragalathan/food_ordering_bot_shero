"""CSV exports cannot run a formula a customer typed (app/core/csv_safe.py)."""

from __future__ import annotations

import io
import pathlib
import re

from app.core import csv_safe


def test_a_cell_that_would_run_as_a_formula_is_made_text():
    for typed in ('=HYPERLINK("http://evil.example","Pay")', "+cmd|' /C calc'!A0", "-2+3+cmd",
                  "@SUM(1+1)", "\t=1+1", "\r=1+1"):
        assert csv_safe.cell(typed) == "'" + typed, typed


def test_ordinary_cells_are_left_alone():
    for value in ("Asha Rao", "", "12 Lake View Road", "-12.50", "+91 98765 43210",
                  "+1 (732) 555-0100", "-5%", 42, None, 3.5):
        assert csv_safe.cell(value) == value, value


def test_the_writer_makes_every_cell_safe():
    out = io.StringIO()
    writer = csv_safe.writer(out)
    writer.writerow(["Name", "Note", "Paid"])
    writer.writerows([["=1+1", "ok", 10], ["Ben", "@here", "-3.00"]])
    assert out.getvalue().splitlines() == ["Name,Note,Paid", "'=1+1,ok,10", "Ben,'@here,-3.00"]


def test_no_export_writes_a_csv_without_it():
    """A new export that reaches for csv.writer directly would bring the hole back."""
    app = pathlib.Path(__file__).resolve().parents[1] / "app"
    direct = [str(path.relative_to(app)) for path in app.rglob("*.py")
              if path.name != "csv_safe.py"
              and re.search(r"^[^#\n]*\bcsv\.writer\(", path.read_text(encoding="utf-8"), re.M)]
    assert direct == []
