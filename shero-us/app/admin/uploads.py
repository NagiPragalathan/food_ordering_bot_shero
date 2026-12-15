"""Reading a CSV the client uploads on an admin page (lead and customer imports).

Columns are matched by name, any case and spacing ("WhatsApp", "whatsapp
number" ...), so the page's own Download CSV can be edited and uploaded back.
Excel's UTF-8 BOM and Windows line ends are fine. A file is refused as a whole
when it is too big or has no WhatsApp column; a bad row is reported by its
line number and the rest still go in.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

MAX_BYTES = 2 * 2**20           # 2 MB
MAX_ROWS = 5000


class UploadError(ValueError):
    """The file cannot be read at all (what to tell the client)."""


@dataclass
class Report:
    added: int = 0
    existing: int = 0
    # Already there, and only their missing name was filled in from the file.
    filled: int = 0
    # (line number in the file, why it was left out)
    skipped: list[tuple[int, str]] = field(default_factory=list)
    # (line number, what to check): added, but a value could not be used
    notes: list[tuple[int, str]] = field(default_factory=list)

    def message(self, noun: str = "lead") -> str:
        parts = [f"{self.added} {noun}{'' if self.added == 1 else 's'} added"]
        if self.existing:
            parts.append(f"{self.existing} already there (left as they were)")
        if self.filled:
            parts.append(f"{self.filled} of them had no name: name filled in")
        if self.skipped:
            lines = ", ".join(f"line {n}: {why}" for n, why in self.skipped[:5])
            more = f" and {len(self.skipped) - 5} more" if len(self.skipped) > 5 else ""
            parts.append(f"{len(self.skipped)} skipped ({lines}{more})")
        if self.notes:
            lines = ", ".join(f"line {n}: {why}" for n, why in self.notes[:5])
            more = f" and {len(self.notes) - 5} more" if len(self.notes) > 5 else ""
            parts.append(f"{len(self.notes)} to check ({lines}{more})")
        return "; ".join(parts) + "."


# The name columns every lead and customer upload reads. "Name in sheet" and
# "Greeted as" are the WhatsApp blast report's (SFT-blast-report.csv, 15 Dec:
# 837 leads went in nameless because no column matched).
NAME_COLUMNS: dict[str, tuple[str, ...]] = {
    "name": ("Name", "Full name", "Customer name", "Name in sheet", "Contact name", "Lead name",
             "Profile name", "WhatsApp name"),
    # Used only when there is no full name: joined as "First Last".
    "first_name": ("First name", "Greeted as"),
    "last_name": ("Last name", "Surname"),
}
NO_NAME = "no name found: name the column \"Name\" to keep the names"


def row_name(row: dict, limit: int = 120) -> str | None:
    """A row's name: the full name, else first and last name joined."""
    name = (row.get("name") or "").strip()
    if not name:
        name = " ".join(p for p in ((row.get("first_name") or "").strip(),
                                    (row.get("last_name") or "").strip()) if p)
    return name[:limit] or None


def key(name: str) -> str:
    """A column name as it is matched: lower case, letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


async def read(upload, aliases: dict[str, tuple[str, ...]], *, required: str) -> list[tuple[int, dict]]:
    """The rows of an uploaded CSV as (line number, {field: value}).

    `aliases` maps each field to the column names that mean it; `required`
    is the field every file must have a column for.
    """
    if upload is None or not hasattr(upload, "read"):
        raise UploadError("Choose a CSV file first.")
    raw = await upload.read(MAX_BYTES + 1)
    if not raw:
        raise UploadError("The file is empty.")
    if len(raw) > MAX_BYTES:
        raise UploadError(f"The file is larger than {MAX_BYTES // 2**20} MB: split it into parts.")
    if raw[:2] == b"PK":
        raise UploadError("That is an Excel file: in Excel use File > Save As > CSV, then upload it.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    # A NUL byte is refused by the database and by the csv module.
    text = text.replace("\x00", "")
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader, None)
        if not header:
            raise UploadError("The file has no header row.")
        lookup = {alias: name for name, names in aliases.items() for alias in map(key, names)}
        columns = {i: lookup[key(h)] for i, h in enumerate(header) if key(h) in lookup}
        if required not in columns.values():
            wanted = " or ".join(f'"{n}"' for n in aliases[required][:2])
            raise UploadError(f"The file needs a {wanted} column (the header row names the columns).")
        rows = []
        for line, values in enumerate(reader, start=2):
            if not any(v.strip() for v in values):
                continue
            if len(rows) >= MAX_ROWS:
                raise UploadError(f"More than {MAX_ROWS} rows: split the file into parts.")
            rows.append((line, {name: (values[i].strip() if i < len(values) else "")
                                for i, name in columns.items()}))
    except csv.Error as exc:
        # An unclosed quote or a cell far too long: the file is not a usable CSV.
        raise UploadError(f"The file could not be read as CSV near line {reader.line_num} "
                          f"({exc}). Save it again as CSV from Excel and retry.") from exc
    return rows


# Excel shows a long number as 9.84001E+11 and can save it that way: its
# digits are gone, so such a cell is never taken for a phone number.
SCIENTIFIC = re.compile(r"^\s*\d(\.\d+)?[eE]\+?\d+\s*$")


def number_problem(raw: str) -> str:
    """Why a row's WhatsApp cell is not a number, as the report says it."""
    if SCIENTIFIC.match(raw or ""):
        return ("Excel shortened the number (like 9.8E+11): format the column as Text "
                "and save again")
    return "no WhatsApp number with its country code"


def whatsapp(raw: str, country_code: str) -> str | None:
    """A WhatsApp number with its country code, digits only; None if it is not one.
    A 10-digit number gets `country_code` in front (the file left it out)."""
    if SCIENTIFIC.match(raw or ""):
        return None
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    code = "".join(ch for ch in (country_code or "") if ch.isdigit())
    if (raw or "").strip().startswith("00"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):     # a national trunk 0 (098400...)
        digits = digits[1:]
    if len(digits) == 10 and code and not (raw or "").strip().startswith("+"):
        digits = code + digits
    return digits if 11 <= len(digits) <= 15 else None
