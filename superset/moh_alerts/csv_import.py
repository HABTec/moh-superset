# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
"""Create or update many alerts from one CSV or Excel (.xlsx) file.

Each row holds the same fields as the /moh/alerts/new form. Instead of a
``sql_query`` a row can name a template (see :mod:`alert_templates`); the SQL
is then written at import time and stored on the alert like hand-written SQL.
Rows are matched to existing alerts by ``name``: a known name is updated, a
new name is created. Nothing is saved unless every row is valid.

The functions here take plain values and lookups, never the Flask request,
so they can be tested without a running app.
"""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass, field
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import openpyxl
from croniter import croniter
from openpyxl.styles import Font
from openpyxl.utils.exceptions import InvalidFileException

from superset.moh_alerts import alert_templates
from superset.moh_alerts.alert_templates import parse_bool, TemplateError
from superset.utils import json

MAX_FILE_BYTES = 1024 * 1024
# An .xlsx file is a zip; this caps its unpacked size so a small upload
# cannot expand into gigabytes of XML.
MAX_XLSX_UNZIPPED_BYTES = 30 * 1024 * 1024
# Longest text an Excel cell can hold.
XLSX_MAX_CELL_CHARS = 32767
XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_ZIP_MAGIC = b"PK\x03\x04"
_OLE_MAGIC = b"\xd0\xcf\x11\xe0"
CLEAR = "-"

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "crontab": "0 8 20 * *",
    "timezone": "Africa/Addis_Ababa",
    "grace_period": 14400,
    "working_timeout": 120,
}

# Text fields stored inside html_extra, as the form does.
EXTRA_TEXT_FIELDS = ("message", "data_source", "time_range", "formula", "threshold")

FORM_COLUMNS = (
    "name",
    "description",
    "enabled",
    "database_id",
    "crontab",
    "timezone",
    "grace_period",
    "working_timeout",
    "dashboard_id",
    "subject_template",
    *EXTRA_TEXT_FIELDS,
    "min_recipient_level",
    "owner_username",
    "html_extra",
    "sql_query",
)
TEMPLATE_COLUMNS = (
    "template",
    "region",
    "region_short",
    "indicator_id",
    "indicator_title",
    "threshold_value",
    "lo",
    "hi",
    "direction",
    "scope",
    "include_zero",
    "reporting_level",
)
ALL_COLUMNS = (*FORM_COLUMNS, *TEMPLATE_COLUMNS)

# Fields that "-" may clear. The others always need a value.
_CLEARABLE = {
    "description",
    "dashboard_id",
    "subject_template",
    "owner_username",
    *EXTRA_TEXT_FIELDS,
}
# html_extra keys a template writes; export leaves them out for template rows.
_GENERATED_EXTRA_KEYS = ("facility_name_col", "period_col", "metric_cols")

_MODEL_FIELDS = (
    "name",
    "description",
    "enabled",
    "database_id",
    "sql_query",
    "crontab",
    "timezone",
    "grace_period",
    "working_timeout",
    "dashboard_id",
    "subject_template",
    "html_extra",
    "owner_id",
)


class CsvFileError(ValueError):
    """The file as a whole cannot be read (encoding, size, header)."""


@dataclass
class Lookups:
    """What the import needs to know about the system, gathered by the caller."""

    existing: dict[str, Any]
    database_ids: set[int]
    default_database_id: int | None
    dashboard_ids: set[int] | None = None
    users: dict[str, int] = field(default_factory=dict)
    regions: set[str] | None = None
    indicators: set[tuple[str, str]] | None = None


@dataclass
class ImportRow:
    """One CSV row after checking: what will happen and the values to save."""

    line: int
    name: str
    action: str = "create"
    errors: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)
    template: str = ""
    test_result: str = ""
    existing_id: int | None = None

    @property
    def ok(self) -> bool:
        return not self.errors


def _norm_header(name: str) -> str:
    return name.strip().lower().replace(" ", "_")


def _parse_table(
    lines: Iterable[tuple[int, list[str]]],
) -> list[tuple[int, dict[str, str]]]:
    """Turn ``(line number, cells)`` pairs, header first, into named rows.

    Unknown column names are an error so typos are not ignored. Empty rows
    are skipped.
    """
    lines = iter(lines)
    try:
        _, header_cells = next(lines)
    except StopIteration as ex:
        raise CsvFileError("The file is empty.") from ex
    header = [_norm_header(h) for h in header_cells]
    while header and not header[-1]:
        header.pop()
    unknown = [h for h in header if h and h not in ALL_COLUMNS]
    if unknown:
        raise CsvFileError(f"Unknown column(s): {', '.join(unknown)}.")
    if "name" not in header:
        raise CsvFileError("The file needs a 'name' column.")
    dupes = {h for h in header if h and header.count(h) > 1}
    if dupes:
        raise CsvFileError(f"Column(s) appear twice: {', '.join(sorted(dupes))}.")

    rows: list[tuple[int, dict[str, str]]] = []
    for line, cells in lines:
        if not any(c.strip() for c in cells):
            continue
        row = {
            h: (cells[i].strip() if i < len(cells) else "")
            for i, h in enumerate(header)
            if h
        }
        rows.append((line, row))
    if not rows:
        raise CsvFileError("The file has a header but no alert rows.")
    return rows


def read_csv(data: bytes | str) -> list[tuple[int, dict[str, str]]]:
    """Return ``(line number, row)`` pairs; raise :class:`CsvFileError`.

    Accepts an Excel UTF-8 BOM and comma or semicolon delimiters.
    """
    if isinstance(data, bytes):
        if len(data) > MAX_FILE_BYTES:
            raise CsvFileError("The file is larger than 1 MB.")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as ex:
            raise CsvFileError(
                "The file is not UTF-8. In Excel use 'Save as > CSV UTF-8', "
                "or upload the .xlsx file itself."
            ) from ex
    else:
        text = data.lstrip("\ufeff")
    if not text.strip():
        raise CsvFileError("The file is empty.")

    first_line = text.splitlines()[0]
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    # line_num is read after each row is pulled, so it is that row's line.
    return _parse_table((reader.line_num, cells) for cells in reader)


def _cell_text(value: Any) -> str:
    """Excel cell value as the text a CSV cell would hold."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _xlsx_sheet(workbook: Any) -> Any:
    """The sheet named "Alerts", else the first sheet."""
    for sheet in workbook.worksheets:
        if sheet.title.strip().lower() == "alerts":
            return sheet
    return workbook.worksheets[0]


def read_xlsx(data: bytes) -> list[tuple[int, dict[str, str]]]:
    """Return ``(Excel row number, row)`` pairs; raise :class:`CsvFileError`.

    Reads the sheet named "Alerts", or the first sheet. Formula cells give
    the value Excel last calculated. Whole numbers stored as 45.0 read as 45
    and TRUE/FALSE read as yes/no.
    """
    if len(data) > MAX_FILE_BYTES:
        raise CsvFileError("The file is larger than 1 MB.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            unzipped = sum(info.file_size for info in archive.infolist())
        if unzipped > MAX_XLSX_UNZIPPED_BYTES:
            raise CsvFileError("The Excel file is too large once unpacked.")
        workbook = openpyxl.load_workbook(
            io.BytesIO(data), read_only=True, data_only=True
        )
    except (zipfile.BadZipFile, InvalidFileException, KeyError, OSError) as ex:
        raise CsvFileError(
            "The Excel file could not be read. Save it again as .xlsx or CSV."
        ) from ex
    try:
        if not workbook.worksheets:
            raise CsvFileError("The Excel file has no sheets.")
        sheet = _xlsx_sheet(workbook)
        return _parse_table(
            (number, [_cell_text(v) for v in values])
            for number, values in enumerate(sheet.iter_rows(values_only=True), 1)
        )
    finally:
        workbook.close()


def is_xlsx(data: bytes | str) -> bool:
    """True when the bytes are an .xlsx (zip) file, whatever its file name."""
    return isinstance(data, bytes) and data.startswith(_ZIP_MAGIC)


def read_upload(data: bytes | str) -> list[tuple[int, dict[str, str]]]:
    """Read an uploaded file as Excel (.xlsx) or CSV, by its content."""
    if isinstance(data, bytes):
        if is_xlsx(data):
            return read_xlsx(data)
        if data.startswith(_OLE_MAGIC):
            raise CsvFileError(
                "Old Excel files (.xls) are not supported. In Excel use "
                "'Save as > Excel Workbook (.xlsx)' or 'CSV UTF-8'."
            )
    return read_csv(data)


def _int(name: str, text: str, low: int | None = None) -> int:
    try:
        value = int(text)
    except ValueError as ex:
        raise TemplateError(f"{name} must be a whole number, got '{text}'") from ex
    if low is not None and value < low:
        raise TemplateError(f"{name} must be {low} or more")
    return value


def _current(alert: Any | None) -> dict[str, Any]:
    if alert is None:
        return {
            "name": "",
            "description": None,
            "enabled": DEFAULTS["enabled"],
            "database_id": None,
            "sql_query": "",
            "crontab": DEFAULTS["crontab"],
            "timezone": DEFAULTS["timezone"],
            "grace_period": DEFAULTS["grace_period"],
            "working_timeout": DEFAULTS["working_timeout"],
            "dashboard_id": None,
            "subject_template": None,
            "html_extra": "{}",
            "owner_id": None,
        }
    return {f: getattr(alert, f, None) for f in _MODEL_FIELDS}


def check_row(  # noqa: C901
    line: int, row: dict[str, str], lookups: Lookups
) -> ImportRow:
    """Check one CSV row and work out the values to save."""
    name = row.get("name", "").strip()
    result = ImportRow(line=line, name=name, template=row.get("template", ""))
    if not name:
        result.errors.append("name is empty")
        return result
    if len(name) > 150:
        result.errors.append("name is longer than 150 characters")

    existing = lookups.existing.get(name)
    result.action = "update" if existing is not None else "create"
    result.existing_id = getattr(existing, "id", None)
    before = _current(existing)
    values = dict(before)
    values["name"] = name
    if existing is None and lookups.default_database_id is not None:
        values["database_id"] = lookups.default_database_id
    try:
        extra: dict[str, Any] = json.loads(before.get("html_extra") or "{}")
    except (TypeError, ValueError):
        extra = {}
    if not isinstance(extra, dict):
        extra = {}

    def cell(key: str) -> str:
        return row.get(key, "").strip()

    # 1. Template: write the SQL and fill empty text cells with defaults.
    if cell("template") and cell("sql_query"):
        result.errors.append("give either a template or a sql_query, not both")
    elif cell("template"):
        try:
            rendered = alert_templates.render(
                {k: row.get(k, "") for k in TEMPLATE_COLUMNS}
            )
        except TemplateError as ex:
            result.errors.append(str(ex))
        else:
            values["sql_query"] = rendered.sql
            extra.update(rendered.html_extra)
            extra["generated_from"] = rendered.params
            for key, text in rendered.defaults.items():
                if key in EXTRA_TEXT_FIELDS:
                    extra[key] = text
                else:
                    values[key] = text
            _check_data(row, lookups, result)
    elif cell("sql_query"):
        extra.pop("generated_from", None)
    elif existing is None:
        result.errors.append("give either a template or a sql_query")
    else:
        for key in TEMPLATE_COLUMNS[1:]:
            if cell(key):
                result.errors.append(
                    f"{key} is set but template is empty; add the template name"
                )
                break

    # 2. Cells typed in the CSV win over defaults and template texts.
    try:
        _apply_cells(row, values, extra, lookups)
    except TemplateError as ex:
        result.errors.append(str(ex))

    if not values.get("sql_query"):
        result.errors.append("the SQL query is empty")
    if values.get("database_id") is None:
        result.errors.append("database_id is empty and no default database exists")

    values["html_extra"] = json.dumps(extra)
    result.values = values
    if existing is not None:
        result.changes = _changes(before, values)
        if not result.changes:
            result.action = "unchanged"
    return result


def _apply_cells(  # noqa: C901
    row: dict[str, str],
    values: dict[str, Any],
    extra: dict[str, Any],
    lookups: Lookups,
) -> None:
    errors: list[str] = []

    for key in FORM_COLUMNS:
        text = row.get(key, "").strip()
        if not text or key in ("name", "html_extra"):
            continue
        if text == CLEAR:
            if key not in _CLEARABLE:
                errors.append(f"{key} cannot be cleared with '-'")
            elif key in EXTRA_TEXT_FIELDS:
                extra.pop(key, None)
            elif key == "owner_username":
                values["owner_id"] = None
            else:
                values[key] = None
            continue
        try:
            _set_cell(key, text, values, extra, lookups)
        except TemplateError as ex:
            errors.append(str(ex))

    if html_extra := row.get("html_extra", "").strip():
        try:
            parsed = json.loads(html_extra)
        except ValueError:
            errors.append("html_extra is not valid JSON")
        else:
            if isinstance(parsed, dict):
                extra.update(parsed)
            else:
                errors.append("html_extra must be a JSON object {...}")

    if errors:
        raise TemplateError("; ".join(errors))


def _set_cell(  # noqa: C901
    key: str,
    text: str,
    values: dict[str, Any],
    extra: dict[str, Any],
    lookups: Lookups,
) -> None:
    if key in EXTRA_TEXT_FIELDS:
        extra[key] = text
    elif key == "enabled":
        values["enabled"] = parse_bool(text)
    elif key == "database_id":
        db_id = _int(key, text)
        if db_id not in lookups.database_ids:
            raise TemplateError(f"database_id {db_id} does not exist")
        values[key] = db_id
    elif key == "dashboard_id":
        dash_id = _int(key, text)
        if lookups.dashboard_ids is not None and dash_id not in lookups.dashboard_ids:
            raise TemplateError(f"dashboard_id {dash_id} does not exist")
        values[key] = dash_id
    elif key == "crontab":
        if not croniter.is_valid(text):
            raise TemplateError(f"crontab '{text}' is not a valid schedule")
        values[key] = text
    elif key == "timezone":
        try:
            ZoneInfo(text)
        except (ZoneInfoNotFoundError, ValueError) as ex:
            raise TemplateError(f"timezone '{text}' is not known") from ex
        values[key] = text
    elif key in ("grace_period", "working_timeout"):
        values[key] = _int(key, text, low=1)
    elif key == "min_recipient_level":
        level = _int(key, text, low=1)
        if level > 7:
            raise TemplateError("min_recipient_level must be from 1 to 7")
        extra["min_recipient_level"] = level
    elif key == "owner_username":
        if text not in lookups.users:
            raise TemplateError(f"owner_username '{text}' is not a user")
        values["owner_id"] = lookups.users[text]
    else:
        # description, subject_template, sql_query
        values[key] = text


def _check_data(row: dict[str, str], lookups: Lookups, result: ImportRow) -> None:
    """Warn early when the region or indicator has no data at all."""
    region = row.get("region", "").strip()
    indicator = row.get("indicator_id", "").strip()
    if lookups.regions is not None and region not in lookups.regions:
        result.errors.append(f"region '{region}' has no data")
    elif (
        lookups.indicators is not None and (region, indicator) not in lookups.indicators
    ):
        result.errors.append(f"indicator {indicator} has no data for {region}")


def _same(old: Any, new: Any) -> bool:
    """Equal, ignoring surrounding whitespace and Windows line endings."""
    if isinstance(old, str) or isinstance(new, str):
        norm = [str(v or "").replace("\r\n", "\n").strip() for v in (old, new)]
        return norm[0] == norm[1]
    return (old or None) == (new or None)


def _changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    for key in _MODEL_FIELDS:
        if key == "html_extra":
            try:
                old = json.loads(before.get(key) or "{}")
            except ValueError:
                old = {}
            new = json.loads(after.get(key) or "{}")
            for k in sorted(set(old) | set(new)):
                if not _same(old.get(k), new.get(k)):
                    changed.append(k)
        elif not _same(before.get(key), after.get(key)):
            changed.append(key)
    return changed


def check_rows(
    rows: Iterable[tuple[int, dict[str, str]]], lookups: Lookups
) -> list[ImportRow]:
    """Check every row, including names that appear more than once."""
    checked = [check_row(line, row, lookups) for line, row in rows]
    seen: dict[str, int] = {}
    for item in checked:
        if not item.name:
            continue
        if item.name in seen:
            item.errors.append(f"same name as line {seen[item.name]}")
        else:
            seen[item.name] = item.line
    return checked


def save_rows(rows: list[ImportRow], session: Any, alert_model: type) -> int:
    """Save all rows in one transaction. Returns how many alerts changed.

    Raises ``ValueError`` without saving anything if any row has errors.
    """
    if any(not r.ok for r in rows):
        raise ValueError("Fix the rows with errors before saving.")
    saved = 0
    try:
        for item in rows:
            if item.action == "unchanged":
                continue
            alert = (
                session.get(alert_model, item.existing_id)
                if item.existing_id is not None
                else None
            ) or alert_model()
            for key in _MODEL_FIELDS:
                setattr(alert, key, item.values.get(key))
            session.add(alert)
            saved += 1
        session.commit()
    except Exception:
        session.rollback()
        raise
    return saved


def export_rows(alerts: Iterable[Any]) -> list[dict[str, Any]]:
    """Existing alerts as rows in the import format.

    Alerts made from a template export their template inputs, so importing
    the file again writes fresh SQL; other alerts export their SQL.
    """
    rows: list[dict[str, Any]] = []
    for alert in alerts:
        try:
            extra = json.loads(alert.html_extra or "{}")
        except ValueError:
            extra = {}
        generated = extra.pop("generated_from", None) or {}
        row: dict[str, Any] = {
            "name": alert.name,
            "description": alert.description or "",
            "enabled": "yes" if alert.enabled else "no",
            "database_id": alert.database_id,
            "crontab": alert.crontab,
            "timezone": alert.timezone,
            "grace_period": alert.grace_period,
            "working_timeout": alert.working_timeout,
            "dashboard_id": alert.dashboard_id or "",
            "subject_template": alert.subject_template or "",
            "owner_username": getattr(getattr(alert, "owner", None), "username", "")
            or "",
        }
        for key in EXTRA_TEXT_FIELDS:
            row[key] = extra.pop(key, "")
        if "min_recipient_level" in extra:
            row["min_recipient_level"] = extra.pop("min_recipient_level")
        if generated:
            for key in _GENERATED_EXTRA_KEYS:
                extra.pop(key, None)
            row.update(generated)
        else:
            row["sql_query"] = alert.sql_query
        if extra:
            row["html_extra"] = json.dumps(extra)
        rows.append(row)
    return rows


def _write_csv(rows: Iterable[dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(ALL_COLUMNS), extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


_XLSX_WIDTHS = {"name": 50, "description": 40, "message": 50, "sql_query": 80}


def _write_xlsx(rows: Iterable[dict[str, Any]]) -> bytes:
    """Rows as an .xlsx workbook with one sheet named "Alerts"."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Alerts"
    columns = list(ALL_COLUMNS)
    for col, name in enumerate(columns, 1):
        cell = sheet.cell(row=1, column=col, value=name)
        cell.font = Font(bold=True)
        letter = cell.column_letter
        sheet.column_dimensions[letter].width = _XLSX_WIDTHS.get(name, 18)
    for row_number, row in enumerate(rows, 2):
        for col, name in enumerate(columns, 1):
            value = row.get(name, "")
            if value is None or value == "":
                continue
            if isinstance(value, str) and len(value) > XLSX_MAX_CELL_CHARS:
                raise CsvFileError(
                    f"'{row.get('name')}': {name} is too long for an Excel "
                    "cell. Use the CSV export instead."
                )
            cell = sheet.cell(row=row_number, column=col, value=value)
            if isinstance(value, str) and value.startswith("="):
                # Keep text such as "=..." as text, never as a formula.
                cell.data_type = "s"
    sheet.freeze_panes = "B2"
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def export_csv(alerts: Iterable[Any]) -> str:
    """Write existing alerts as CSV in the import format."""
    return _write_csv(export_rows(alerts))


def export_xlsx(alerts: Iterable[Any]) -> bytes:
    """Write existing alerts as an Excel workbook in the import format."""
    return _write_xlsx(export_rows(alerts))


SAMPLE_ROWS: list[dict[str, str]] = [
    {
        "name": "Example - Dire Dawa - ANC 8+ Contact Coverage",
        "template": "below_target",
        "region": "Dire Dawa City Administration",
        "region_short": "Dire Dawa",
        "indicator_id": "HC8b6otA0nz",
        "indicator_title": "ANC 8+ contact coverage",
        "threshold_value": "45",
        "scope": "woreda_hc",
        "dashboard_id": "3",
        "formula": "Pregnant women with 8 or more ANC contacts / expected "
        "pregnancies x 100",
    },
    {
        "name": "Example - Dire Dawa - Mortality Rate in ICU",
        "template": "above_limit",
        "region": "Dire Dawa City Administration",
        "region_short": "Dire Dawa",
        "indicator_id": "srZPnvmUo5r",
        "indicator_title": "ICU mortality",
        "threshold_value": "25",
        "scope": "hospital",
        "dashboard_id": "3",
    },
    {
        "name": "Example - Sidama - Contraceptive Acceptance Rate (CAR)",
        "template": "band",
        "region": "Sidama Region",
        "region_short": "Sidama",
        "indicator_id": "VGp83gMzReC",
        "indicator_title": "contraceptive acceptance rate",
        "lo": "90",
        "hi": "98",
        "scope": "level3",
        "dashboard_id": "3",
    },
    {
        "name": "Example - Dire Dawa - PLHIV Who Know Their Status",
        "template": "region_latest",
        "region": "Dire Dawa City Administration",
        "region_short": "Dire Dawa",
        "indicator_id": "rR9bDeLBZpQ",
        "indicator_title": "the percentage of PLHIV who know their status",
        "threshold_value": "90",
        "direction": "below",
        "dashboard_id": "3",
    },
]


def _sample_rows() -> list[dict[str, str]]:
    # enabled is left empty: new alerts start disabled and existing alerts
    # keep their current state.
    return [{"crontab": "0 8 20 * *", **row} for row in SAMPLE_ROWS]


def sample_csv() -> str:
    """A header row plus one example row per template."""
    return _write_csv(_sample_rows())


def sample_xlsx() -> bytes:
    """The sample rows as an Excel workbook."""
    return _write_xlsx(_sample_rows())
