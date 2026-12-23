import type { Page, Route } from '@playwright/test';

import {
  BOARD_THEMES,
  DATA_SOURCES,
  FEED_DETAILS,
  FEED_SIGNALS,
  HOME_DASHBOARD,
  SOURCE_CONNECTIONS,
  SPEC_APPROVED_DETAIL,
  SPEC_EXPORT_BUNDLE,
  SPEC_LIST,
  SPEC_OUTCOMES,
  SURVEY_CONFIRM,
  SURVEY_HISTORY,
  SURVEY_VALIDATION,
} from './fixtures';

// The app fetches cross-origin (frontend on :3100, API base on :8000), so
// fulfilled responses need CORS headers and OPTIONS preflights must succeed.
const CORS_HEADERS = {
  'access-control-allow-origin': '*',
  'access-control-allow-methods': 'GET,POST,PUT,PATCH,DELETE,OPTIONS',
  'access-control-allow-headers': 'authorization,content-type',
};

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({
    status,
    headers: { ...CORS_HEADERS, 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
}

/**
 * Intercepts every backend API call the smoke pages make and answers from
 * fixtures. Unhandled API paths get an empty list so incidental widgets
 * (notifications, etc.) stay quiet instead of erroring.
 */
export async function mockApi(
  page: Page,
  options: { feedSignals?: typeof FEED_SIGNALS } = {}
): Promise<void> {
  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();

    if (method === 'OPTIONS') {
      return route.fulfill({ status: 204, headers: CORS_HEADERS });
    }

    if (path === '/api/dashboard/home') return json(route, HOME_DASHBOARD);
    if (path === '/api/notifications') return json(route, []);
    if (path === '/api/data-sources') return json(route, DATA_SOURCES);
    if (path === '/api/source-connections' && method === 'GET') {
      return json(route, SOURCE_CONNECTIONS);
    }
    if (path === '/api/survey-import/history') return json(route, SURVEY_HISTORY);
    if (path === '/api/survey-import/validate') return json(route, SURVEY_VALIDATION);
    if (path === '/api/survey-import/confirm') return json(route, SURVEY_CONFIRM);
    if (path === '/api/themes/board') return json(route, BOARD_THEMES);

    // Specs → tasks → outcomes (v1.1 full-loop smoke)
    if (path === '/api/specs/outcomes') return json(route, SPEC_OUTCOMES);
    if (path === '/api/specs' && method === 'GET') return json(route, SPEC_LIST);
    if (path === `/api/specs/${SPEC_APPROVED_DETAIL.id}/export`) {
      return route.fulfill({
        status: 200,
        headers: { ...CORS_HEADERS, 'content-type': 'text/markdown; charset=utf-8' },
        body: SPEC_EXPORT_BUNDLE,
      });
    }
    if (path === `/api/specs/${SPEC_APPROVED_DETAIL.id}/tasks/github` && method === 'POST') {
      const exportedTasks = SPEC_APPROVED_DETAIL.tasks.map((task) => ({
        ...task,
        issue_url: `https://github.com/acme/roadmap/issues/${100 + task.number}`,
        issue_number: 100 + task.number,
      }));
      return json(route, {
        repo: 'acme/roadmap',
        created: exportedTasks.length,
        results: exportedTasks.map((task) => ({
          number: task.number,
          title: task.title,
          status: 'created',
          issue_url: task.issue_url,
          error: null,
        })),
        tasks: exportedTasks,
      });
    }
    if (path === `/api/specs/${SPEC_APPROVED_DETAIL.id}`) {
      return json(route, SPEC_APPROVED_DETAIL);
    }

    if (path === '/api/feed' || path === '/api/feed/summary') {
      const source = url.searchParams.get('source');
      const sentiment = url.searchParams.get('sentiment');
      let rows = options.feedSignals ?? FEED_SIGNALS;
      if (source) rows = rows.filter((row) => row.source_type === source);
      if (sentiment) rows = rows.filter((row) => row.sentiment === sentiment);
      if (path === '/api/feed/summary') {
        const bySource: Record<string, number> = {};
        for (const row of rows) bySource[row.source_type] = (bySource[row.source_type] ?? 0) + 1;
        return json(route, { total: rows.length, by_source: bySource });
      }
      const offset = Number(url.searchParams.get('offset'));
      return json(route, rows.slice(offset, offset + Number(url.searchParams.get('limit'))));
    }

    const feedDetailMatch = path.match(/^\/api\/feed\/([^/]+)$/);
    if (feedDetailMatch) {
      const listed = options.feedSignals?.find((row) => row.id === feedDetailMatch[1]);
      const detail = listed
        ? { ...listed, content_text: `Full text of ${listed.id}`, metadata_json: {} }
        : FEED_DETAILS[feedDetailMatch[1]];
      return detail
        ? json(route, detail)
        : json(route, { detail: 'Signal not found' }, 404);
    }

    return json(route, []);
  });
}
