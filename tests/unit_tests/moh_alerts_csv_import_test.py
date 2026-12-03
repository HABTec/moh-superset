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
"""Alert SQL templates and the CSV import of alerts."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from superset.moh_alerts import csv_import
from superset.moh_alerts.alert_templates import render, TemplateError
from superset.utils import json

DD = "Dire Dawa City Administration"


def _lookups(**existing: Any) -> csv_import.Lookups:
    return csv_import.Lookups(
        existing=dict(existing),
        database_ids={1, 2},
        default_database_id=1,
        dashboard_ids={3},
        users={"admin": 7},
        regions={DD, "Sidama Region"},
        indicators={(DD, "HC8b6otA0nz"), ("Sidama Region", "VGp83gMzReC")},
    )


def _row(**cells: str) -> dict[str, str]:
    base = {
        "name": "DD - ANC8",
        "template": "below_target",
        "region": DD,
        "indicator_id": "HC8b6otA0nz",
        "threshold_value": "45",
        "scope": "woreda_hc",
    }
    base.update(cells)
    return {k: v for k, v in base.items() if v is not None}


def _alert(**fields: Any) -> SimpleNamespace:
    values = {
        "id": 11,
        "name": "DD - ANC8",
        "description": "old",
        "enabled": True,
        "database_id": 1,
        "sql_query": "SELECT 1 AS org_unit_id",
        "crontab": "0 8 20 * *",
        "timezone": "Africa/Addis_Ababa",
        "grace_period": 14400,
        "working_timeout": 120,
        "dashboard_id": 3,
        "subject_template": "[DD] {alert_name}",
        "html_extra": json.dumps({"formula": "a / b"}),
        "owner_id": None,
        "owner": None,
    }
    values.update(fields)
    return SimpleNamespace(**values)


def test_below_target_writes_woreda_and_health_centre_sql() -> None:
    out = render(_row())
    assert f"region = '{DD}'" in out.sql
    assert "indicator_id = 'HC8b6otA0nz'" in out.sql
    assert "AND value > 0 AND value < 45" in out.sql
    assert "facilitytype = 'Health Centers'" in out.sql
    assert "`Unit type`" in out.sql
    assert out.html_extra["metric_cols"] == [
        "Unit type",
        "Value",
        "Alert when",
        "Status",
    ]
    assert out.html_extra["min_recipient_level"] == 2
    assert out.defaults["threshold"] == "Alert when the value is below 45 (target)."


def test_templates_read_the_optimized_table() -> None:
    sql = render(_row()).sql
    assert "FROM moh.optimized_indicator_data_values" in sql
    assert "dataset_core_v2" not in sql


def test_include_zero_drops_the_zero_guard() -> None:
    out = render(_row(include_zero="yes", threshold_value="20", scope="facility"))
    assert "AND value < 20" in out.sql
    assert "value > 0" not in out.sql


def test_above_limit_hospital_has_no_unit_type_column() -> None:
    out = render(_row(template="above_limit", threshold_value="0.2", scope="hospital"))
    assert "AND value > 0.2" in out.sql
    assert "`Unit type`" not in out.sql
    assert "facilitytype = 'Hospitals'" in out.sql


def test_band_with_both_limits_and_with_hi_only() -> None:
    both = render(_row(template="band", lo="90", hi="98", scope="level3"))
    assert "(value >= 98 OR (value > 0 AND value <= 90))" in both.sql
    assert "'Possible outlier - check the data'" in both.sql
    hi_only = render(_row(template="band", hi="100", scope="level3"))
    assert "AND value >= 100" in hi_only.sql
    assert "Under performance" not in hi_only.sql


def test_region_latest_uses_level_two_and_its_own_latest_period() -> None:
    out = render(
        _row(
            template="region_latest", scope="", direction="below", threshold_value="90"
        )
    )
    assert "org_unit_level = 2" in out.sql
    assert "SELECT max(period)" in out.sql
    assert "AND value > 0 AND value < 90" in out.sql


@pytest.mark.parametrize(
    "cells, message",
    [
        ({"indicator_id": "x' OR 1=1 --"}, "indicator_id"),
        ({"region": "Dire'; DROP TABLE x; --"}, "region"),
        ({"scope": "everything"}, "scope"),
        ({"threshold_value": "45; DROP"}, "number"),
        ({"template": "nope"}, "template"),
        ({"template": "band", "lo": "98", "hi": "90"}, "lo smaller"),
        ({"template": "region_latest", "scope": "", "direction": ""}, "direction"),
    ],
)
def test_bad_template_inputs_are_rejected(cells: dict[str, str], message: str) -> None:
    with pytest.raises(TemplateError, match=message):
        render(_row(**cells))


def test_read_csv_handles_bom_and_semicolons() -> None:
    rows = csv_import.read_csv("﻿Name;Template\nA;band\n;\n".encode())
    assert rows == [(2, {"name": "A", "template": "band"})]


@pytest.mark.parametrize(
    "text, message",
    [
        ("", "empty"),
        ("name,colour\nA,red\n", "Unknown column"),
        ("template\nband\n", "'name' column"),
        ("name\n", "no alert rows"),
        ("name,name\nA,B\n", "twice"),
    ],
)
def test_read_csv_rejects_bad_files(text: str, message: str) -> None:
    with pytest.raises(csv_import.CsvFileError, match=message):
        csv_import.read_csv(text.encode())


def test_new_alert_gets_defaults_and_starts_disabled() -> None:
    item = csv_import.check_row(2, _row(dashboard_id="3"), _lookups())
    assert item.ok, item.errors
    assert item.action == "create"
    values = item.values
    assert values["enabled"] is False
    assert values["database_id"] == 1
    assert values["crontab"] == "0 8 20 * *"
    assert values["dashboard_id"] == 3
    extra = json.loads(values["html_extra"])
    assert extra["generated_from"]["indicator_id"] == "HC8b6otA0nz"
    assert extra["message"].startswith("The units below")


def test_update_keeps_empty_cells_and_dash_clears() -> None:
    item = csv_import.check_row(
        2, _row(formula="-", crontab=""), _lookups(**{"DD - ANC8": _alert()})
    )
    assert item.ok, item.errors
    assert item.action == "update"
    assert item.existing_id == 11
    assert item.values["enabled"] is True
    assert item.values["subject_template"] == "[DD] {alert_name}"
    assert "formula" not in json.loads(item.values["html_extra"])
    assert "sql_query" in item.changes


def test_own_sql_row_without_template() -> None:
    item = csv_import.check_row(
        2,
        {"name": "Custom", "sql_query": "SELECT 1 AS org_unit_id", "enabled": "yes"},
        _lookups(),
    )
    assert item.ok, item.errors
    assert item.values["enabled"] is True
    assert item.values["sql_query"] == "SELECT 1 AS org_unit_id"


@pytest.mark.parametrize(
    "cells, message",
    [
        ({"sql_query": "SELECT 1"}, "not both"),
        ({"template": "", "indicator_id": ""}, "template or a sql_query"),
        ({"crontab": "every day"}, "crontab"),
        ({"timezone": "Mars/Base"}, "timezone"),
        ({"dashboard_id": "99"}, "dashboard_id 99"),
        ({"database_id": "5"}, "database_id 5"),
        ({"owner_username": "ghost"}, "owner_username"),
        ({"crontab": "-"}, "cannot be cleared"),
        ({"html_extra": "[1]"}, "JSON object"),
        ({"enabled": "maybe"}, "yes or no"),
        ({"region": "Afar Region"}, "no data"),
        ({"indicator_id": "AAAAAAAAAAA"}, "has no data for"),
    ],
)
def test_row_errors(cells: dict[str, str], message: str) -> None:
    item = csv_import.check_row(2, _row(**cells), _lookups())
    assert not item.ok
    assert any(message in e for e in item.errors), item.errors


def test_duplicate_names_are_flagged() -> None:
    rows = csv_import.check_rows([(2, _row()), (3, _row())], _lookups())
    assert rows[0].ok
    assert "same name as line 2" in rows[1].errors


class _Session:
    def __init__(self, fail: bool = False) -> None:
        self.added: list[Any] = []
        self.committed = False
        self.rolled_back = False
        self.fail = fail
        self.stored = {11: _alert()}

    def get(self, _model: type, key: int) -> Any:
        return self.stored.get(key)

    def add(self, obj: Any) -> None:
        if self.fail:
            raise RuntimeError("boom")
        self.added.append(obj)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


class _Alert(SimpleNamespace):
    pass


def test_save_rows_updates_by_id_and_creates_new() -> None:
    lookups = _lookups(**{"DD - ANC8": _alert()})
    rows = csv_import.check_rows(
        [(2, _row(threshold_value="50")), (3, _row(name="DD - New"))], lookups
    )
    session = _Session()
    assert csv_import.save_rows(rows, session, _Alert) == 2
    assert session.committed
    assert session.added[0] is session.stored[11]
    assert "value < 50" in session.stored[11].sql_query
    assert isinstance(session.added[1], _Alert)
    assert session.added[1].enabled is False


def test_save_rows_saves_nothing_when_a_row_has_errors() -> None:
    rows = csv_import.check_rows(
        [(2, _row()), (3, _row(name="B", crontab="x"))], _lookups()
    )
    session = _Session()
    with pytest.raises(ValueError, match="Fix the rows"):
        csv_import.save_rows(rows, session, _Alert)
    assert not session.added
    assert not session.committed


def test_save_rows_rolls_back_on_failure() -> None:
    rows = csv_import.check_rows([(2, _row(name="B"))], _lookups())
    session = _Session(fail=True)
    with pytest.raises(RuntimeError):
        csv_import.save_rows(rows, session, _Alert)
    assert session.rolled_back
    assert not session.committed


def test_export_then_import_is_unchanged() -> None:
    made = csv_import.check_row(2, _row(region_short="DD"), _lookups())
    template_alert = _alert(
        **{k: made.values[k] for k in csv_import._MODEL_FIELDS}  # noqa: SLF001
    )
    custom = _alert(
        id=12, name="Custom", sql_query="SELECT 1 AS org_unit_id\r\n", html_extra="{}"
    )
    lookups = _lookups(**{"DD - ANC8": template_alert, "Custom": custom})
    text = csv_import.export_csv([template_alert, custom])
    rows = csv_import.check_rows(csv_import.read_csv(text), lookups)
    assert [(r.name, r.action, r.errors) for r in rows] == [
        ("DD - ANC8", "unchanged", []),
        ("Custom", "unchanged", []),
    ]


def test_sample_csv_rows_are_all_valid() -> None:
    lookups = _lookups()
    lookups.regions = None
    lookups.indicators = None
    rows = csv_import.check_rows(csv_import.read_csv(csv_import.sample_csv()), lookups)
    assert len(rows) == 4
    assert all(r.ok for r in rows), [r.errors for r in rows]
    assert all(r.values["enabled"] is False for r in rows)


def _xlsx(rows: list[list[Any]], title: str = "Alerts") -> bytes:
    import io

    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def test_read_xlsx_gives_excel_row_numbers_and_plain_text() -> None:
    data = _xlsx(
        [
            ["Name", "Threshold Value", "Enabled", "Lo", None],
            ["A", 45.0, True, 0.2],
            [None, None, None, None],
            ["B", 45, False, None],
        ]
    )
    assert csv_import.read_upload(data) == [
        (2, {"name": "A", "threshold_value": "45", "enabled": "yes", "lo": "0.2"}),
        (4, {"name": "B", "threshold_value": "45", "enabled": "no", "lo": ""}),
    ]


def test_read_xlsx_prefers_the_alerts_sheet() -> None:
    import io

    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.active.title = "Notes"
    workbook.active.append(["read me"])
    workbook.create_sheet("Alerts").append(["name"])
    workbook["Alerts"].append(["A"])
    out = io.BytesIO()
    workbook.save(out)
    assert csv_import.read_upload(out.getvalue()) == [(2, {"name": "A"})]


def test_read_xlsx_header_errors_match_csv() -> None:
    with pytest.raises(csv_import.CsvFileError, match="Unknown column"):
        csv_import.read_upload(_xlsx([["name", "colour"], ["A", "red"]]))


@pytest.mark.parametrize(
    "data, message",
    [
        (b"\xd0\xcf\x11\xe0rest", "Old Excel"),
        (b"PK\x03\x04broken", "could not be read"),
    ],
)
def test_bad_excel_files_are_rejected(data: bytes, message: str) -> None:
    with pytest.raises(csv_import.CsvFileError, match=message):
        csv_import.read_upload(data)


def test_xlsx_unpacked_size_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(csv_import, "MAX_XLSX_UNZIPPED_BYTES", 100)
    with pytest.raises(csv_import.CsvFileError, match="too large"):
        csv_import.read_upload(_xlsx([["name"], ["A"]]))


def test_export_xlsx_then_import_is_unchanged() -> None:
    made = csv_import.check_row(2, _row(region_short="DD"), _lookups())
    template_alert = _alert(
        **{k: made.values[k] for k in csv_import._MODEL_FIELDS}  # noqa: SLF001
    )
    custom = _alert(
        id=12,
        name="Custom",
        sql_query="SELECT 1 AS org_unit_id\nFROM t",
        html_extra="{}",
        description="=SUM(A1)",
    )
    lookups = _lookups(**{"DD - ANC8": template_alert, "Custom": custom})
    data = csv_import.export_xlsx([template_alert, custom])
    assert csv_import.is_xlsx(data)
    rows = csv_import.check_rows(csv_import.read_upload(data), lookups)
    assert [(r.name, r.action, r.errors) for r in rows] == [
        ("DD - ANC8", "unchanged", []),
        ("Custom", "unchanged", []),
    ]


def test_sample_xlsx_rows_are_all_valid() -> None:
    lookups = _lookups()
    lookups.regions = None
    lookups.indicators = None
    rows = csv_import.check_rows(
        csv_import.read_upload(csv_import.sample_xlsx()), lookups
    )
    assert len(rows) == 4
    assert all(r.ok for r in rows), [r.errors for r in rows]
