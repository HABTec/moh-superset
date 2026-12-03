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
"""Administrative UI for the MoH hierarchical alert service (Section 12).

Route group /moh/alerts, gated to administrators. Provides listing, create/
edit, dry-run (test), run-now and delivery-history pages.

This module is imported by ``superset_config.py`` during config loading, at
which point the SQLAlchemy models cannot be imported yet (the encryption
factory is not initialized). All model/db/task access therefore happens
inside functions via the ``_load_*`` helpers.
"""

from __future__ import annotations

import base64
import binascii
import logging
from typing import Any, TYPE_CHECKING

from flask import (
    Blueprint,
    current_app,
    redirect,
    render_template,
    request,
    Response,
    url_for,
)
from flask.typing import ResponseReturnValue
from flask_login import current_user

from superset.moh_alerts import csv_import
from superset.moh_alerts.connection import get_moh_database
from superset.moh_alerts.email_renderer import ABOUT_DATA_FIELDS
from superset.moh_alerts.recipient_resolver import min_recipient_level
from superset.utils import json

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

moh_alerts_bp = Blueprint(
    "moh_alerts",
    __name__,
    url_prefix="/moh/alerts",
    template_folder="templates",
)


def _load_db() -> Any:
    from superset.extensions import db  # pylint: disable=import-outside-toplevel

    return db


def _load_models() -> Any:
    from superset.models.moh_alert import (  # pylint: disable=import-outside-toplevel
        MohAlert,
        MohAlertDelivery,
        MohAlertDeliveryRecipient,
    )

    return MohAlert, MohAlertDelivery, MohAlertDeliveryRecipient


def _load_database_model() -> Any:
    from superset.models.core import Database  # pylint: disable=import-outside-toplevel

    return Database


def _load_resolve() -> Any:
    from superset.moh_alerts.recipient_resolver import resolve  # noqa: PLC0415

    return resolve


def _load_execute() -> Any:
    from superset.moh_alerts.tasks import execute  # noqa: PLC0415

    return execute


def _require_admin() -> bool:
    if not getattr(current_user, "is_authenticated", False):
        return False
    return current_app.appbuilder.sm.is_admin()


def _denied() -> Any:
    if not getattr(current_user, "is_authenticated", False):
        return redirect("/login/")
    return render_template("moh_alerts/denied.html"), 403


@moh_alerts_bp.route("/")
def list_alerts():
    if not _require_admin():
        return _denied()
    db = _load_db()
    alert_model, _, _ = _load_models()
    alerts = db.session.query(alert_model).order_by(alert_model.id).all()
    return render_template("moh_alerts/list.html", alerts=alerts)


@moh_alerts_bp.route("/new", methods=["GET", "POST"])
@moh_alerts_bp.route("/<int:alert_id>/edit", methods=["GET", "POST"])
def upsert(alert_id: int | None = None):
    if not _require_admin():
        return _denied()
    db = _load_db()
    database_model = _load_database_model()
    alert_model, _, _ = _load_models()
    databases = db.session.query(database_model).all()

    alert = db.session.get(alert_model, alert_id) if alert_id else alert_model()

    if request.method == "POST":
        alert.name = request.form.get("name") or alert.name
        alert.description = request.form.get("description") or None
        alert.enabled = bool(request.form.get("enabled"))
        alert.database_id = int(request.form.get("database_id") or alert.database_id)
        alert.sql_query = request.form.get("sql_query") or alert.sql_query
        alert.crontab = request.form.get("crontab") or alert.crontab
        alert.timezone = request.form.get("timezone") or "Africa/Addis_Ababa"
        alert.grace_period = int(request.form.get("grace_period") or 14400)
        alert.working_timeout = int(request.form.get("working_timeout") or 120)
        alert.dashboard_id = (
            int(request.form["dashboard_id"])
            if request.form.get("dashboard_id")
            else None
        )
        alert.subject_template = request.form.get("subject_template") or None
        extra = json.loads(request.form.get("html_extra") or "{}")
        for key in ("message", *(key for key, _ in ABOUT_DATA_FIELDS)):
            value = (request.form.get(key) or "").strip()
            if value:
                extra[key] = value
            else:
                extra.pop(key, None)
        alert.html_extra = json.dumps(extra)
        alert.owner_id = (
            int(request.form["owner_id"]) if request.form.get("owner_id") else None
        )
        db.session.add(alert)
        db.session.commit()
        return redirect(url_for("moh_alerts.list_alerts"))

    return render_template(
        "moh_alerts/form.html",
        alert=alert,
        databases=databases,
        is_new=alert_id is None,
        extra=json.loads(alert.html_extra or "{}"),
    )


@moh_alerts_bp.route("/<int:alert_id>/toggle", methods=["POST"])
def toggle(alert_id: int):
    if not _require_admin():
        return _denied()
    db = _load_db()
    alert_model, _, _ = _load_models()
    if alert := db.session.get(alert_model, alert_id):
        alert.enabled = not alert.enabled
        db.session.commit()
    return redirect(url_for("moh_alerts.list_alerts"))


@moh_alerts_bp.route("/<int:alert_id>/run", methods=["POST"])
def run_now(alert_id: int):
    if not _require_admin():
        return _denied()
    db = _load_db()
    alert_model, _, _ = _load_models()
    execute = _load_execute()
    if alert := db.session.get(alert_model, alert_id):
        execute.apply_async((alert.id,))
        logger.info("moh alert %s run-now dispatched", alert_id)
    return redirect(url_for("moh_alerts.list_alerts"))


@moh_alerts_bp.route("/<int:alert_id>/test", methods=["POST"])
def test(alert_id: int):
    if not _require_admin():
        return _denied()
    db = _load_db()
    alert_model, _, _ = _load_models()
    databases = db.session.query(_load_database_model()).all()
    alert = db.session.get(alert_model, alert_id)
    if alert is None:
        return redirect(url_for("moh_alerts.list_alerts"))

    # Dry-run: evaluate + resolve recipients, never send.
    result: dict[str, Any] = {
        "alert": alert,
        "databases": databases,
        "extra": json.loads(alert.html_extra or "{}"),
        "test": None,
    }
    try:
        database = get_moh_database(alert.database_id)
        with database.get_sqla_engine() as engine:
            with engine.connect() as conn:
                # Sent as written, matching scheduled runs (no "%" doubling)
                rows = [
                    dict(r) for r in conn.exec_driver_sql(alert.sql_query).mappings()
                ]
        valid = [r for r in rows if r.get("org_unit_id")]
        seen = {}
        for r in valid:
            seen.setdefault(str(r["org_unit_id"]), r)

        schema = current_app.config.get("MOH_ORG_UNITS_SCHEMA", "moh")
        org_table = current_app.config.get("MOH_ORG_UNITS_TABLE", "org_units")
        user_table = current_app.config.get(
            "MOH_USER_ORG_UNITS_TABLE", "dim_user_orgunit"
        )
        per_user, ignored = _load_resolve()(
            database,
            seen.keys(),
            schema=schema,
            org_units_table=org_table,
            user_org_units_table=user_table,
            min_level=min_recipient_level(result["extra"]),
        )
        result["test"] = {
            "facilities": len(seen),
            "ignored": ignored,
            "recipients": {
                username: len(facilities) for username, facilities in per_user.items()
            },
        }
    except Exception as ex:  # pylint: disable=broad-except
        result["test"] = {"error": f"{type(ex).__name__}: {ex}"}

    return render_template("moh_alerts/form.html", **result)


@moh_alerts_bp.route("/<int:alert_id>/deliveries")
def deliveries(alert_id: int):
    if not _require_admin():
        return _denied()
    db = _load_db()
    alert_model, delivery_model, _ = _load_models()
    alert = db.session.get(alert_model, alert_id)
    if alert is None:
        return redirect(url_for("moh_alerts.list_alerts"))
    rows = (
        db.session.query(delivery_model)
        .filter(delivery_model.alert_id == alert_id)
        .order_by(delivery_model.started_at.desc())
        .all()
    )
    return render_template("moh_alerts/deliveries.html", alert=alert, rows=rows)


def _import_lookups(rows: list[tuple[int, dict[str, str]]]) -> csv_import.Lookups:
    """Gather what the CSV check needs: alerts, databases, dashboards, users
    and, when the warehouse answers, which regions and indicators have data."""
    from superset.models.dashboard import Dashboard  # noqa: PLC0415

    db = _load_db()
    alert_model, _, _ = _load_models()
    database_ids = {d.id for d in db.session.query(_load_database_model()).all()}
    default_db = (
        1 if 1 in database_ids else (min(database_ids) if database_ids else None)
    )
    user_model = current_app.appbuilder.sm.user_model
    lookups = csv_import.Lookups(
        existing={a.name.strip(): a for a in db.session.query(alert_model).all()},
        database_ids=database_ids,
        default_database_id=default_db,
        dashboard_ids={d_id for (d_id,) in db.session.query(Dashboard.id).all()},
        users={u.username: u.id for u in db.session.query(user_model).all()},
    )

    indicator_ids = sorted(
        {
            row.get("indicator_id", "").strip()
            for _, row in rows
            if csv_import.alert_templates.INDICATOR_RE.match(
                row.get("indicator_id", "").strip()
            )
        }
    )
    if default_db is None or not any(row.get("template") for _, row in rows):
        return lookups
    data_table = csv_import.alert_templates.DATA_TABLE
    try:
        database: Any = get_moh_database(default_db)
        with database.get_sqla_engine() as engine, engine.connect() as conn:
            lookups.regions = {
                str(r[0])
                for r in conn.exec_driver_sql(
                    f"SELECT DISTINCT region FROM {data_table}"  # noqa: S608
                )
            }
            if indicator_ids:
                # ids are checked against ^[A-Za-z0-9]{11}$ above
                id_list = ", ".join(f"'{i}'" for i in indicator_ids)
                lookups.indicators = {
                    (str(r[0]), str(r[1]))
                    for r in conn.exec_driver_sql(
                        f"SELECT region, indicator_id FROM {data_table} "  # noqa: S608
                        f"WHERE indicator_id IN ({id_list}) "
                        "GROUP BY region, indicator_id"
                    )
                }
    except Exception:  # pylint: disable=broad-except
        logger.warning("moh alert import: data check skipped", exc_info=True)
        lookups.regions = None
        lookups.indicators = None
    return lookups


def _test_rows(rows: list[csv_import.ImportRow]) -> None:
    """Run each valid row's SQL and note how many units it would flag now."""
    for item in rows:
        if not item.ok:
            continue
        try:
            database: Any = get_moh_database(item.values["database_id"])
            with database.get_sqla_engine() as engine, engine.connect() as conn:
                found = conn.exec_driver_sql(item.values["sql_query"]).fetchall()
            item.test_result = f"{len(found)} unit(s) flagged now"
        except Exception as ex:  # pylint: disable=broad-except
            item.errors.append(f"SQL failed: {type(ex).__name__}: {ex}"[:500])


def _import_upload() -> bytes | str:
    """The uploaded file, or the file the preview sent back on confirm."""
    upload = request.files.get("file")
    if upload and upload.filename:
        return upload.read()
    if request.form.get("xlsx_b64"):
        # The confirm step sends an uploaded Excel file back as base64.
        try:
            return base64.b64decode(request.form["xlsx_b64"], validate=True)
        except (binascii.Error, ValueError):
            return b""
    return request.form.get("csv_text", "")


@moh_alerts_bp.route("/import", methods=["GET", "POST"])
def import_csv() -> ResponseReturnValue:
    """Upload Excel or CSV, preview what each row will do, then confirm to save."""
    if not _require_admin():
        return _denied()
    context: dict[str, Any] = {
        "rows": None,
        "csv_text": "",
        "xlsx_b64": "",
        "error": None,
        "saved": None,
        "templates": csv_import.alert_templates.TEMPLATE_NAMES,
        "scopes": csv_import.alert_templates.SCOPES,
        "columns": csv_import.ALL_COLUMNS,
    }
    if request.method == "GET":
        return render_template("moh_alerts/import.html", **context)

    raw = _import_upload()
    try:
        parsed = csv_import.read_upload(raw)
    except csv_import.CsvFileError as ex:
        context["error"] = str(ex)
        return render_template("moh_alerts/import.html", **context)

    rows = csv_import.check_rows(parsed, _import_lookups(parsed))
    if request.form.get("test_queries"):
        _test_rows(rows)
    context["rows"] = rows
    if csv_import.is_xlsx(raw) and isinstance(raw, bytes):
        context["xlsx_b64"] = base64.b64encode(raw).decode("ascii")
    else:
        context["csv_text"] = raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw

    if request.form.get("action") == "confirm":
        if any(not r.ok for r in rows):
            context["error"] = "Nothing was saved: fix the rows with errors first."
        else:
            alert_model, _, _ = _load_models()
            context["saved"] = csv_import.save_rows(
                rows, _load_db().session, alert_model
            )
            logger.info("moh alert import saved %s alert(s)", context["saved"])
    return render_template("moh_alerts/import.html", **context)


@moh_alerts_bp.route("/import/sample.csv")
def import_sample() -> ResponseReturnValue:
    if not _require_admin():
        return _denied()
    return Response(
        csv_import.sample_csv(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=moh_alerts_sample.csv"},
    )


@moh_alerts_bp.route("/import/sample.xlsx")
def import_sample_xlsx() -> ResponseReturnValue:
    if not _require_admin():
        return _denied()
    return Response(
        csv_import.sample_xlsx(),
        mimetype=csv_import.XLSX_MIMETYPE,
        headers={"Content-Disposition": "attachment; filename=moh_alerts_sample.xlsx"},
    )


@moh_alerts_bp.route("/export.xlsx")
def export_alerts_xlsx() -> ResponseReturnValue:
    if not _require_admin():
        return _denied()
    alert_model, _, _ = _load_models()
    alerts = _load_db().session.query(alert_model).order_by(alert_model.id).all()
    try:
        data = csv_import.export_xlsx(alerts)
    except csv_import.CsvFileError as ex:
        return Response(str(ex), status=422, mimetype="text/plain")
    return Response(
        data,
        mimetype=csv_import.XLSX_MIMETYPE,
        headers={"Content-Disposition": "attachment; filename=moh_alerts.xlsx"},
    )


@moh_alerts_bp.route("/export.csv")
def export_alerts() -> ResponseReturnValue:
    if not _require_admin():
        return _denied()
    alert_model, _, _ = _load_models()
    alerts = _load_db().session.query(alert_model).order_by(alert_model.id).all()
    return Response(
        "\ufeff" + csv_import.export_csv(alerts),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=moh_alerts.csv"},
    )
