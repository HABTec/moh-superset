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
"""
AHEAD Ethiopia dashboard page: an iframe wrapper around the external AHEAD
Ethiopia 2025 app.

Renders a single page at /ahead/ (any signed-in user) which embeds the URL in
the AHEAD_DASHBOARD_IFRAME_URL setting. If the setting is empty the page shows
a "not configured" placeholder with instructions.

``?embedded=1`` drops the page header so the app can fill a Markdown iframe on
a dashboard tab (the "Multisource" tab of the Health Intelligence dashboard).

The route overrides Superset's default CSP for this page so the browser
permits the iframe to the configured origin; the default
``default-src 'self'`` would otherwise block it.
"""

from __future__ import annotations

import logging
from urllib.parse import urlparse

from flask import (
    Blueprint,
    current_app,
    make_response,
    redirect,
    render_template,
    request,
)
from flask_login import current_user

from superset.superset_typing import FlaskResponse

logger = logging.getLogger(__name__)

ahead_bp = Blueprint(
    "ahead",
    __name__,
    template_folder="templates",
)


def _require_login() -> FlaskResponse | None:
    """Return a redirect if the user isn't authenticated; None if they are."""
    if not getattr(current_user, "is_authenticated", False):
        return redirect(f"/login/?next={request.path}")
    return None


@ahead_bp.route("/ahead/")
def ahead_dashboard_page() -> FlaskResponse:
    """Serve the AHEAD Ethiopia page (iframe to the external app)."""
    if (denied := _require_login()) is not None:
        return denied

    iframe_url = current_app.config.get("AHEAD_DASHBOARD_IFRAME_URL", "")
    embedded = request.args.get("embedded") == "1"
    resp = make_response(
        render_template(
            "superset/ahead.html",
            iframe_url=iframe_url,
            embedded=embedded,
        )
    )

    # Page-specific CSP so the browser allows the external frame.
    if iframe_url:
        parsed = urlparse(iframe_url)
        if parsed.scheme and parsed.netloc:
            target_origin = f"{parsed.scheme}://{parsed.netloc}"
            resp.headers["Content-Security-Policy"] = (
                f"default-src 'self'; "
                f"img-src 'self' data: {target_origin}; "
                f"style-src 'self' 'unsafe-inline'; "
                f"script-src 'self'; "
                f"frame-src 'self' {target_origin}; "
                f"connect-src 'self' {target_origin}; "
                # Only portal pages may frame this page (the dashboard tab).
                f"frame-ancestors 'self'"
            )
    resp.headers.pop("X-Frame-Options", None)
    return resp
