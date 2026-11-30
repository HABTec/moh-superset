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
import { getExternalDashboardTabUrl } from './externalDashboardTabs';

test('the AHEAD tab on dashboard 3 shows the AHEAD page', () => {
  expect(getExternalDashboardTabUrl(3, 'AHEAD')).toBe('/ahead/?embedded=1');
  expect(getExternalDashboardTabUrl(3, '  ahead ')).toBe('/ahead/?embedded=1');
});

test('dashboard 8 keeps its Systems monitoring and PHC tabs', () => {
  expect(getExternalDashboardTabUrl(8, 'Digital Systems Monitoring')).toBe(
    'https://system.dhis.et',
  );
  expect(getExternalDashboardTabUrl(8, 'PHC')).toContain(
    'public.tableau.com/views/PHCDashboard2026',
  );
});

test('other tabs and dashboards render their own charts', () => {
  expect(getExternalDashboardTabUrl(3, 'PHC')).toBeNull();
  expect(getExternalDashboardTabUrl(8, 'AHEAD')).toBeNull();
  expect(getExternalDashboardTabUrl(3, 'Multisource')).toBeNull();
  expect(getExternalDashboardTabUrl(undefined, 'AHEAD')).toBeNull();
  expect(getExternalDashboardTabUrl(3, undefined)).toBeNull();
});
