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
"""SQL templates that write an alert's query from a few plain inputs.

Used by the CSV import: a row names a template (``below_target``,
``above_limit``, ``band`` or ``region_latest``) and gives the region,
indicator, limits and scope. :func:`render` checks every input and returns
the SQL plus default texts (message, threshold, html_extra, ...). The SQL is
written once, at import time, and stored on the alert like hand-written SQL.

Every value that reaches the SQL is checked against a strict pattern or a
fixed list first, so a CSV cell can never inject SQL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

TEMPLATE_NAMES = ("below_target", "above_limit", "band", "region_latest")

# Indicator values per org unit and month. Same data and sort key as
# moh.dataset_core_v2; the live alerts read this table.
DATA_TABLE = "moh.optimized_indicator_data_values"

# Where each alert looks. Facility types come from moh.facility_types, which
# lists every facility (hospitals, health centres, health posts, clinics), so
# hospital-only filters must name the type explicitly.
SCOPES: dict[str, tuple[str, str]] = {
    "level3": ("org_unit_level = 3", "zones / level-3 units"),
    "level3_no_hospital": (
        "org_unit_level = 3\n"
        "  AND orgunit NOT IN (SELECT facilityid FROM moh.facility_types "
        "WHERE facilitytype = 'Hospitals')",
        "zones / level-3 units without hospitals",
    ),
    "woreda_hc": (
        "((org_unit_level = 3 AND orgunit NOT IN "
        "(SELECT facilityid FROM moh.facility_types))\n"
        "       OR orgunit IN (SELECT facilityid FROM moh.facility_types "
        "WHERE facilitytype = 'Health Centers'))",
        "woredas and health centres",
    ),
    "facility": (
        "orgunit IN (SELECT facilityid FROM moh.facility_types "
        "WHERE facilitytype != 'Health Post')",
        "health facilities (no health posts)",
    ),
    "hospital": (
        "orgunit IN (SELECT facilityid FROM moh.facility_types "
        "WHERE facilitytype = 'Hospitals')",
        "hospitals",
    ),
    "hosp_hc": (
        "orgunit IN (SELECT facilityid FROM moh.facility_types "
        "WHERE facilitytype IN ('Hospitals', 'Health Centers'))",
        "hospitals and health centres",
    ),
}
# Scopes that mix kinds of unit get a "Unit type" column in the email.
_MIXED_SCOPES = {"woreda_hc", "facility", "hosp_hc"}

_UNIT_TYPE_SQL = (
    "multiIf(orgunit IN (SELECT facilityid FROM moh.facility_types "
    "WHERE facilitytype = 'Hospitals'), 'Hospital',\n"
    "               orgunit IN (SELECT facilityid FROM moh.facility_types "
    "WHERE facilitytype = 'Health Centers'), 'Health centre',\n"
    "               orgunit IN (SELECT facilityid FROM moh.facility_types), "
    "'Clinic / other facility', 'Woreda') AS `Unit type`"
)

_PERIOD_LABEL = (
    "concat(ifNull(month_name, ''), ' ', fiscal_year, ' EFY') AS period_label"
)

# The chosen month is the latest one where the number of reporting units is
# at least 80% of the most seen in the last four reported months, so a month
# that is still filling in is not used.
_UNIT_SQL = """WITH reporting AS (
    SELECT period, uniqExact(orgunit) AS units
    FROM {{ table }}
    WHERE period >= toString((toYear(today()) - 9) * 100)
      AND region = '{{ region }}'
      AND indicator_id = '{{ indicator_id }}'
      AND org_unit_level >= {{ reporting_level }}
    GROUP BY period
),
chosen AS (
    SELECT max(period) AS period FROM reporting
    WHERE units >= 0.8 * (
        SELECT max(units)
        FROM (SELECT units FROM reporting ORDER BY period DESC LIMIT 4)
    )
)
SELECT orgunit AS org_unit_id,
       trim(org_unit_name) AS org_unit_name,
{% if unit_type %}       {{ unit_type }},
{% endif %}       round(value, 1) AS `Value`,
       '{{ when }}' AS `Alert when`,
       {{ status }} AS `Status`,
       {{ period_label }}
FROM {{ table }}
WHERE region = '{{ region }}'
  AND indicator_id = '{{ indicator_id }}'
  AND {{ scope_sql }}
  AND period = (SELECT period FROM chosen)
  AND {{ condition }}
ORDER BY {% if unit_type %}`Unit type` DESC, {% endif %}value {{ order }}"""

_REGION_SQL = """SELECT orgunit AS org_unit_id,
       trim(org_unit_name) AS org_unit_name,
       round(value, 1) AS `Value`,
       '{{ when }}' AS `Alert when`,
       {{ status }} AS `Status`,
       {{ period_label }}
FROM {{ table }}
WHERE region = '{{ region }}'
  AND indicator_id = '{{ indicator_id }}'
  AND org_unit_level = 2
  AND period = (
      SELECT max(period) FROM {{ table }}
      WHERE region = '{{ region }}' AND indicator_id = '{{ indicator_id }}'
        AND org_unit_level = 2
  )
  AND {{ condition }}"""

_ENV = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)

INDICATOR_RE = re.compile(r"^[A-Za-z0-9]{11}$")
# Region names are put inside quotes in the SQL: letters, digits, spaces and
# a few punctuation marks only, never a quote or backslash.
_REGION_RE = re.compile(r"^[A-Za-z0-9 .,()&/-]{2,100}$")

_TRUE = {"yes", "y", "true", "1"}
_FALSE = {"no", "n", "false", "0"}


class TemplateError(ValueError):
    """Raised when template inputs are missing or invalid."""


@dataclass
class Rendered:
    """The SQL written by a template plus the default texts for the form."""

    sql: str
    defaults: dict[str, str]
    html_extra: dict[str, Any]
    params: dict[str, Any] = field(default_factory=dict)


def parse_bool(value: str | None, default: bool = False) -> bool:
    """Read yes/no/true/false/1/0 (any case); empty gives ``default``."""
    text = (value or "").strip().lower()
    if not text:
        return default
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise TemplateError(f"'{value}' is not yes or no")


def _number(name: str, value: Any) -> float | None:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError as ex:
        raise TemplateError(f"{name} must be a number, got '{text}'") from ex


def fmt_number(value: float) -> str:
    """Print 45.0 as '45' and 0.2 as '0.2'."""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _clean(params: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
    """Check every input and return the values used to render the SQL."""
    template = str(params.get("template") or "").strip()
    if template not in TEMPLATE_NAMES:
        raise TemplateError(
            f"template must be one of {', '.join(TEMPLATE_NAMES)}, got '{template}'"
        )
    region = str(params.get("region") or "").strip()
    if not _REGION_RE.match(region):
        raise TemplateError(
            "region is missing or has characters that are not allowed "
            "(letters, digits, spaces and . , ( ) & / - only)"
        )
    indicator_id = str(params.get("indicator_id") or "").strip()
    if not INDICATOR_RE.match(indicator_id):
        raise TemplateError(
            f"indicator_id must be an 11-character DHIS2 id, got '{indicator_id}'"
        )
    title = str(params.get("indicator_title") or "").strip() or indicator_id

    scope = str(params.get("scope") or "").strip() or (
        "region" if template == "region_latest" else "level3"
    )
    if template == "region_latest":
        if scope != "region":
            raise TemplateError("region_latest only checks the whole region")
    elif scope not in SCOPES:
        raise TemplateError(f"scope must be one of {', '.join(SCOPES)}, got '{scope}'")

    level_text = str(params.get("reporting_level") or "").strip() or "4"
    if not level_text.isdigit() or not 2 <= int(level_text) <= 7:
        raise TemplateError("reporting_level must be a whole number from 2 to 7")

    threshold = _number("threshold_value", params.get("threshold_value"))
    lo = _number("lo", params.get("lo"))
    hi = _number("hi", params.get("hi"))
    direction = str(params.get("direction") or "").strip().lower()

    if template in ("below_target", "above_limit") and threshold is None:
        raise TemplateError(f"{template} needs threshold_value")
    if template == "band":
        if lo is None and hi is None:
            raise TemplateError("band needs lo, hi or both")
        if lo is not None and hi is not None and lo >= hi:
            raise TemplateError("band needs lo smaller than hi")
    if template == "region_latest":
        if threshold is None:
            raise TemplateError("region_latest needs threshold_value")
        if direction not in ("below", "above"):
            raise TemplateError("region_latest needs direction: below or above")

    return {
        "template": template,
        "region": region,
        "region_short": str(params.get("region_short") or "").strip(),
        "indicator_id": indicator_id,
        "indicator_title": title,
        "scope": scope,
        "reporting_level": int(level_text),
        "threshold_value": threshold,
        "lo": lo,
        "hi": hi,
        "direction": direction,
        "include_zero": parse_bool(str(params.get("include_zero") or "")),
    }


def _rule(p: dict[str, Any]) -> dict[str, str]:
    """The alert condition, the 'Alert when' text and the status text."""
    zero_guard = "" if p["include_zero"] else "value > 0 AND "
    template = p["template"]
    if template == "region_latest":
        template = "below_target" if p["direction"] == "below" else "above_limit"

    if template == "below_target":
        t = fmt_number(p["threshold_value"])
        return {
            "condition": f"{zero_guard}value < {t}",
            "when": f"< {t}",
            "status": "'Below target'",
            "order": "ASC",
            "message": f"The units below reported {p['indicator_title']} below "
            f"the target of {t}. Please review the data and the service.",
            "threshold": f"Alert when the value is below {t} (target).",
        }
    if template == "above_limit":
        t = fmt_number(p["threshold_value"])
        return {
            "condition": f"value > {t}",
            "when": f"> {t}",
            "status": "'Above the limit'",
            "order": "DESC",
            "message": f"The units below reported {p['indicator_title']} above "
            f"the limit of {t}. Please review the data and the service.",
            "threshold": f"Alert when the value is above {t} (limit).",
        }

    # band: >= hi is a possible outlier, <= lo is below the annual plan
    lo, hi = p["lo"], p["hi"]
    parts, when, texts = [], [], []
    if hi is not None:
        h = fmt_number(hi)
        parts.append(f"value >= {h}")
        when.append(f">= {h}")
        texts.append(f"{h} or more may be a data error (outlier)")
    if lo is not None:
        lo_text = fmt_number(lo)
        parts.append(
            f"({zero_guard}value <= {lo_text})" if zero_guard else f"value <= {lo_text}"
        )
        when.insert(0, f"<= {lo_text}")
        texts.append(f"{lo_text} or less is below the annual plan")
    if hi is not None and lo is not None:
        status = (
            f"if(value >= {fmt_number(hi)}, 'Possible outlier - check the data', "
            "'Under performance (below annual plan)')"
        )
    elif hi is not None:
        status = "'Possible outlier - check the data'"
    else:
        status = "'Under performance (below annual plan)'"
    return {
        "condition": f"({' OR '.join(parts)})" if len(parts) > 1 else parts[0],
        "when": " or ".join(when),
        "status": status,
        "order": "DESC",
        "message": f"The units below reported {p['indicator_title']} outside the "
        f"expected range. {'; '.join(texts)}.",
        "threshold": "Alert when the value is "
        + " or ".join(
            (
                [f"{fmt_number(hi)} or more (possible outlier / data error)"]
                if hi is not None
                else []
            )
            + (
                [f"{fmt_number(lo)} or less (below the annual plan)"]
                if lo is not None
                else []
            )
        )
        + ".",
    }


def render(params: dict[str, Any]) -> Rendered:
    """Write the SQL and default texts for one alert.

    ``params`` holds the CSV template columns (template, region,
    indicator_id, indicator_title, threshold_value, lo, hi, direction, scope,
    include_zero, reporting_level, region_short). Raises
    :class:`TemplateError` when an input is missing or not allowed.
    """
    p = _clean(params)
    rule = _rule(p)
    region_scope = p["scope"] == "region"
    mixed = p["scope"] in _MIXED_SCOPES

    values = {
        "region": p["region"],
        "indicator_id": p["indicator_id"],
        "reporting_level": p["reporting_level"],
        "unit_type": _UNIT_TYPE_SQL if mixed else "",
        "scope_sql": "" if region_scope else SCOPES[p["scope"]][0],
        "period_label": _PERIOD_LABEL,
        "table": DATA_TABLE,
        **{k: rule[k] for k in ("condition", "when", "status", "order")},
    }
    sql = _ENV.from_string(_REGION_SQL if region_scope else _UNIT_SQL).render(**values)

    metric_cols = (["Unit type"] if mixed else []) + ["Value", "Alert when", "Status"]
    html_extra: dict[str, Any] = {
        "facility_name_col": "org_unit_name",
        "period_col": "period_label",
        "metric_cols": metric_cols,
        "min_recipient_level": 2,
    }
    where = "the whole region" if region_scope else SCOPES[p["scope"]][1]
    message = rule["message"]
    if region_scope:
        message = message.replace("The units below", "The region")
    defaults = {
        "description": f"{p['indicator_title']} ({p['indicator_id']}), "
        f"{p['region']} - checks {where}.",
        "message": message,
        "threshold": rule["threshold"],
        "data_source": f"DHIS2 indicator {p['indicator_title']} "
        f"({p['indicator_id']}), {p['region']}.",
        "time_range": "Latest month available"
        if region_scope
        else "Latest month with complete reporting",
    }
    if p["region_short"]:
        defaults["subject_template"] = (
            f"[{p['region_short']}] {{alert_name}} - {{period}}"
        )

    kept = {
        k: v
        for k, v in params.items()
        if k
        in (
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
        and str(v or "").strip()
    }
    return Rendered(
        sql=sql,
        defaults=defaults,
        html_extra=html_extra,
        params={k: str(v).strip() for k, v in kept.items()},
    )
