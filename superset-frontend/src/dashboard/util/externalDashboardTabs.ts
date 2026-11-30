/**
 * Licensed to the Apache Software Foundation (ASF) under one
 * or more contributor license agreements.  See the NOTICE file
 * distributed with this work for additional information
 * regarding copyright ownership.  The ASF licenses this file
 * to you under the Apache License, Version 2.0 (the
 * "License"); you may not use this file except in compliance
 * with the License.  You may obtain a copy of the License at
 *
 *   http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing,
 * software distributed under the License is distributed on an
 * "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
 * KIND, either express or implied.  See the License for the
 * specific language governing permissions and limitations
 * under the License.
 */

/**
 * Dashboard tabs that show an external dashboard instead of their own charts.
 * Keyed by dashboard id, then by the tab title (trimmed, lower case).
 */
const EXTERNAL_DASHBOARD_TABS: Record<number, Record<string, string>> = {
  3: {
    // AHEAD Ethiopia 2025 (Shiny app), served through the portal's /ahead/ page
    ahead: '/ahead/?embedded=1',
  },
  8: {
    'digital systems monitoring': 'https://system.dhis.et',
    phc: 'https://public.tableau.com/views/PHCDashboard2026/EthiopiaPHCDashboard2026?:embed=y&:showVizHome=no',
  },
};

/**
 * Returns the external dashboard URL a tab should show, or null when the tab
 * renders its own charts.
 */
export function getExternalDashboardTabUrl(
  dashboardId: number | undefined,
  tabTitle: string | undefined,
): string | null {
  if (dashboardId === undefined || !tabTitle) {
    return null;
  }
  return (
    EXTERNAL_DASHBOARD_TABS[dashboardId]?.[tabTitle.trim().toLowerCase()] ??
    null
  );
}
