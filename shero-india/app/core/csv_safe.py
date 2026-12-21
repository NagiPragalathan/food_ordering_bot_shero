"""CSV exports that a spreadsheet cannot be tricked by.

A cell that starts with = + - @ (or a tab or carriage return) is run as a
formula by Excel and Google Sheets. A customer chooses their own name, notes
and address, so "=HYPERLINK(...)" typed on WhatsApp would run on the computer
of whoever opens the export. Such a cell gets a leading apostrophe, which
spreadsheets show as plain text. Plain numbers ("-12.50", "+91 98765 43210")
are left as they are.
"""

from __future__ import annotations

import csv
import re

RISKY = ("=", "+", "-", "@", "\t", "\r")
# Digits with a phone number's or an amount's own punctuation: no letters, so
# nothing a spreadsheet can call.
_NUMBER = re.compile(r"[+-]?[\d\s,.()-]*\d[\d\s,.()%-]*")


def cell(value):
    if not isinstance(value, str) or not value.startswith(RISKY):
        return value
    if value[0] in "+-" and _NUMBER.fullmatch(value):
        return value
    return "'" + value


class _Writer:
    def __init__(self, out, **options) -> None:
        self._writer = csv.writer(out, **options)

    def writerow(self, row) -> None:
        self._writer.writerow([cell(value) for value in row])

    def writerows(self, rows) -> None:
        for row in rows:
            self.writerow(row)


def writer(out, **options) -> _Writer:
    """csv.writer, with every cell made safe."""
    return _Writer(out, **options)
