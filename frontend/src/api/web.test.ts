import { afterEach, describe, expect, it, vi } from 'vitest';
import { desktopApi, isDesktopBridge, isWebMode } from './desktop';
import { createWebApi, WEB_REFRESH_STORAGE_KEY, webApi } from './web';

vi.mock('@tauri-apps/api/core', () => ({
  invoke: vi.fn(),
}));

import { invoke } from '@tauri-apps/api/core';

const UUID = {
  user: '00000000-0000-4000-8000-000000000001',
  radar: '00000000-0000-4000-8000-000000000011',
  source: '00000000-0000-4000-8000-000000000021',
  run: '00000000-0000-4000-8000-000000000031',
  idempotency: '00000000-0000-4000-8000-000000000041',
  document: '00000000-0000-4000-8000-000000000051',
  analysis: '00000000-0000-4000-8000-000000000061',
  opportunity: '00000000-0000-4000-8000-000000000071',
  score: '00000000-0000-4000-8000-000000000072',
  notification: '00000000-0000-4000-8000-000000000081',
  bookmark: '00000000-0000-4000-8000-000000000091',
};

function memoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    get length() {
      return store.size;
    },
    clear() {
      store.clear();
    },
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    key(index: number) {
      return Array.from(store.keys())[index] ?? null;
    },
    removeItem(key: string) {
      store.delete(key);
    },
    setItem(key: string, value: string) {
      store.set(key, value);
    },
  };
}

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  const isNoContent = status === 204;
  return new Response(isNoContent ? null : JSON.stringify(body), {
    status,
    headers: {
      ...(isNoContent ? {} : { 'Content-Type': 'application/json' }),
      ...headers,
    },
  });
}

function rawUser() {
  return {
    id: UUID.user,
    email: 'analyst@example.com',
    display_name: 'Policy Analyst',
    is_active: true,
    profile: {},
    created_at: '2026-10-20T00:00:00Z',
    updated_at: '2026-10-20T00:00:00Z',
  };
}

function rawAuth(access = 'access-1', refresh = 'refresh-1') {
  return {
    user: rawUser(),
    tokens: {
      access_token: access,
      refresh_token: refresh,
      token_type: 'bearer',
      expires_in: 900,
    },
  };
}

function rawRadar(overrides: Record<string, unknown> = {}) {
  return {
    id: UUID.radar,
    name: 'EU Policy & Grants',
    description: 'Track EU funding calls',
    goal: 'Find relevant EU tenders and grants',
    radar_type: 'policy',
    categories: ['grants'],
    keywords: ['horizon'],
    status: 'active',
    notification_threshold: 75,
    created_at: '2026-10-20T00:00:00Z',
    updated_at: '2026-10-20T00:00:00Z',
    ...overrides,
  };
}

function rawSource(overrides: Record<string, unknown> = {}) {
  return {
    id: UUID.source,
    name: 'Grants.gov RSS',
    source_type: 'rss',
    url: 'https://grants.gov/rss/feed.xml',
    normalized_url: 'https://grants.gov/rss/feed.xml',
    poll_interval_minutes: 60,
    status: 'active',
    source_family: 'opportunity',
    ...overrides,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.mocked(invoke).mockReset();
  webApi.clearSession();
});

describe('dual-mode routing (desktop.ts)', () => {
  it('routes through Web fetch when __TAURI_INTERNALS__ is absent', async () => {
    vi.stubGlobal('window', { location: { origin: 'http://127.0.0.1:1420' }, sessionStorage: memoryStorage() });
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValueOnce(
      jsonResponse({ status: 'ready', checks: { database: 'ok', redis: 'ok' } }),
    );
    vi.stubGlobal('fetch', fetchMock);

    expect(isDesktopBridge()).toBe(false);
    expect(isWebMode()).toBe(true);

    const status = await desktopApi.status();
    expect(status).toEqual({ available: true, origin: 'http://127.0.0.1:1420/api/v1' });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/v1/health/ready');
    expect(invoke).not.toHaveBeenCalled();
  });

  it('routes through Tauri invoke when __TAURI_INTERNALS__ is present and strips sourceFamily on createSource', async () => {
    vi.stubGlobal('window', { __TAURI_INTERNALS__: {}, location: { origin: 'http://tauri.localhost' } });
    vi.mocked(invoke)
      .mockResolvedValueOnce({ available: true, origin: 'http://127.0.0.1:8000/api/v1' })
      .mockResolvedValueOnce({
        id: UUID.source,
        name: 'Policy Portal',
        sourceType: 'rss',
        url: 'https://example.gov/rss',
        normalizedUrl: 'https://example.gov/rss',
        pollIntervalMinutes: 60,
        status: 'active',
      });

    expect(isDesktopBridge()).toBe(true);
    expect(isWebMode()).toBe(false);

    const status = await desktopApi.status();
    expect(status.available).toBe(true);
    expect(invoke).toHaveBeenNthCalledWith(1, 'bridge_status', undefined);

    await desktopApi.createSource({
      name: 'Policy Portal',
      sourceType: 'rss',
      url: 'https://example.gov/rss',
      pollIntervalMinutes: 60,
      sourceFamily: 'policy',
    });
    expect(invoke).toHaveBeenNthCalledWith(2, 'sources_create', {
      input: {
        name: 'Policy Portal',
        sourceType: 'rss',
        url: 'https://example.gov/rss',
        pollIntervalMinutes: 60,
      },
    });
  });
});

describe('status and readiness probing', () => {
  it('returns available:false on static preview 404/HTML when using default /api/v1', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response('<html>Not Found</html>', { status: 404, headers: { 'Content-Type': 'text/html' } }));
    const api = createWebApi({ baseUrl: '/api/v1', explicitBaseUrl: false, fetchImpl: fetchMock, storage: memoryStorage() });

    await expect(api.status()).resolves.toEqual({ available: false });
  });

  it('returns available:true on 503 FlowTracer error envelope and surfaces ready error cleanly', async () => {
    const errorBody = {
      error: {
        code: 'service_not_ready',
        message: 'Service dependencies are not ready',
        details: { checks: { database: 'error', redis: 'ok' } },
        request_id: 'req-503',
      },
    };
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(jsonResponse(errorBody, 503))
      .mockResolvedValueOnce(jsonResponse(errorBody, 503));
    const api = createWebApi({ baseUrl: '/api/v1', explicitBaseUrl: false, fetchImpl: fetchMock, storage: memoryStorage() });

    await expect(api.status()).resolves.toEqual({ available: true, origin: '/api/v1' });
    await expect(api.ready()).rejects.toEqual({
      kind: 'api',
      message: 'Service dependencies are not ready',
      status: 503,
      code: 'service_not_ready',
      requestId: 'req-503',
    });
  });

  it('returns available:true when explicit baseUrl is configured even if backend is offline', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockRejectedValueOnce(new TypeError('Failed to fetch'));
    const api = createWebApi({
      baseUrl: 'https://api.flowtracer.example/api/v1',
      explicitBaseUrl: true,
      fetchImpl: fetchMock,
      storage: memoryStorage(),
    });

    await expect(api.status()).resolves.toEqual({
      available: true,
      origin: 'https://api.flowtracer.example/api/v1',
    });
  });
});

describe('authentication, refresh rotation, and logout fencing', () => {
  it('stores only refresh token in sessionStorage, keeps access token in memory, and clears on logout', async () => {
    const storage = memoryStorage();
    const calls: Array<{ url: string; method: string; body: unknown }> = [];
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ url, method, body });
      if (url.endsWith('/auth/register')) return jsonResponse(rawAuth('mem-access', 'sess-refresh'), 201);
      if (url.endsWith('/auth/logout')) return jsonResponse(null, 204);
      return jsonResponse({}, 404);
    });
    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });

    const session = await api.register('analyst@example.com', 'super-secret-password', 'Policy Analyst');
    expect(session).toEqual({
      authenticated: true,
      user: { id: UUID.user, email: 'analyst@example.com', displayName: 'Policy Analyst', isActive: true },
    });
    expect(calls[0]?.body).toEqual({
      email: 'analyst@example.com',
      password: 'super-secret-password',
      display_name: 'Policy Analyst',
    });
    expect(storage.getItem(WEB_REFRESH_STORAGE_KEY)).toBe('sess-refresh');
    expect(storage.length).toBe(1);
    expect(api.hasStoredSession()).toBe(true);

    await api.logout();
    expect(storage.getItem(WEB_REFRESH_STORAGE_KEY)).toBeNull();
    expect(api.hasStoredSession()).toBe(false);
    expect(calls[1]).toEqual({
      url: '/api/v1/auth/logout',
      method: 'POST',
      body: { refresh_token: 'sess-refresh' },
    });
  });

  it('performs single-flight 401 token refresh rotation for concurrent requests', async () => {
    const storage = memoryStorage();
    let refreshCount = 0;
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth('old-access', 'refresh-1'), 200);
      if (url.endsWith('/auth/refresh')) {
        refreshCount += 1;
        await new Promise(resolve => setTimeout(resolve, 15));
        const body = JSON.parse(String(init?.body));
        expect(body).toEqual({ refresh_token: 'refresh-1' });
        return jsonResponse(
          { tokens: { access_token: 'new-access', refresh_token: 'refresh-2', token_type: 'bearer', expires_in: 900 } },
          200,
        );
      }
      if (auth !== 'Bearer new-access') {
        return jsonResponse(
          { error: { code: 'invalid_access_token', message: 'Expired', details: {}, request_id: 'req-401' } },
          401,
        );
      }
      if (url.endsWith('/users/me')) return jsonResponse(rawUser(), 200);
      if (url.includes('/radars?')) return jsonResponse({ items: [rawRadar()], page: 1, page_size: 100, total: 1 }, 200);
      return jsonResponse({}, 404);
    });
    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    const [me, radars] = await Promise.all([api.me(), api.radars()]);
    expect(refreshCount).toBe(1);
    expect(me.displayName).toBe('Policy Analyst');
    expect(radars.items[0]?.radarType).toBe('policy');
    expect(storage.getItem(WEB_REFRESH_STORAGE_KEY)).toBe('refresh-2');
  });

  it('clears sessionStorage when refresh fails with 401 and fences in-flight requests on logout', async () => {
    const storage = memoryStorage();
    let releaseMe: (() => void) | undefined;
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth('access-1', 'refresh-1'), 200);
      if (url.endsWith('/auth/logout')) return jsonResponse(null, 204);
      if (url.endsWith('/users/me')) {
        await new Promise<void>(resolve => {
          releaseMe = resolve;
        });
        return jsonResponse(rawUser(), 200);
      }
      if (url.endsWith('/auth/refresh')) {
        return jsonResponse(
          { error: { code: 'invalid_refresh_token', message: 'Revoked', details: {}, request_id: 'req-revoked' } },
          401,
        );
      }
      return jsonResponse({}, 404);
    });
    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    const inFlight = api.me();
    await Promise.resolve();
    await api.logout();
    releaseMe?.();
    await expect(inFlight).rejects.toMatchObject({ kind: 'stale_session' });

    storage.setItem(WEB_REFRESH_STORAGE_KEY, 'expired-refresh');
    await expect(api.refresh()).rejects.toMatchObject({
      kind: 'api',
      status: 401,
      code: 'invalid_refresh_token',
      requestId: 'req-revoked',
    });
    expect(storage.getItem(WEB_REFRESH_STORAGE_KEY)).toBeNull();
  });
});

describe('error normalization and input validation', () => {
  it('rejects redirects, non-envelope HTTP errors, network failures, and unsafe UUID paths', async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(null, { status: 302, headers: { Location: 'https://evil.example/' } }))
      .mockResolvedValueOnce(new Response('Bad Gateway', { status: 502 }))
      .mockRejectedValueOnce(new TypeError('Network down'));
    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage: memoryStorage() });

    await expect(api.ready()).rejects.toMatchObject({ kind: 'redirect_denied', status: 302 });
    await expect(api.ready()).rejects.toMatchObject({ kind: 'http', status: 502 });
    await expect(api.ready()).rejects.toMatchObject({ kind: 'network' });

    const beforeCalls = fetchMock.mock.calls.length;
    await expect(api.radar('../escape')).rejects.toMatchObject({ kind: 'invalid_input' });
    await expect(api.opportunity(`${UUID.opportunity}?extra=1`)).rejects.toMatchObject({ kind: 'invalid_input' });
    expect(fetchMock.mock.calls.length).toBe(beforeCalls);
  });
});

describe('core endpoints and snake_case <-> camelCase contract mapping', () => {
  it('maps radars, sources, collection, intelligence, memory, opportunities, and notifications accurately', async () => {
    const storage = memoryStorage();
    const seen: Array<{ method: string; url: string; body?: unknown; idempotencyKey?: string }> = [];

    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      const headers = (init?.headers as Record<string, string> | undefined) ?? {};
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      seen.push({ method, url, body, idempotencyKey: headers['Idempotency-Key'] });

      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth(), 200);
      if (url === '/api/v1/radars' && method === 'POST') return jsonResponse(rawRadar(), 201);
      if (url === `/api/v1/radars/${UUID.radar}` && method === 'GET') return jsonResponse(rawRadar(), 200);
      if (url === `/api/v1/radars/${UUID.radar}` && method === 'PATCH') {
        return jsonResponse(rawRadar({ name: 'Updated Radar', notification_threshold: 80 }), 200);
      }
      if (url === `/api/v1/radars/${UUID.radar}/pause`) return jsonResponse(rawRadar({ status: 'paused' }), 200);
      if (url === `/api/v1/radars/${UUID.radar}/resume`) return jsonResponse(rawRadar({ status: 'active' }), 200);
      if (url === `/api/v1/radars/${UUID.radar}` && method === 'DELETE') return jsonResponse(null, 204);

      if (url === '/api/v1/sources?page=1&page_size=20') {
        return jsonResponse({ items: [rawSource()], page: 1, page_size: 20, total: 1 }, 200);
      }
      if (url === `/api/v1/radars/${UUID.radar}/sources?page=1&page_size=20`) {
        return jsonResponse({ items: [rawSource()], page: 1, page_size: 20, total: 1 }, 200);
      }
      if (url === '/api/v1/sources' && method === 'POST') return jsonResponse(rawSource(), 201);
      if (url === `/api/v1/radars/${UUID.radar}/sources/${UUID.source}`) return jsonResponse(null, 204);
      if (url === `/api/v1/sources/${UUID.source}/collect`) {
        return jsonResponse(
          { run_id: UUID.run, status: 'queued' },
          202,
          { Location: `/api/v1/collection-runs/${UUID.run}` },
        );
      }
      if (url === `/api/v1/collection-runs/${UUID.run}`) {
        return jsonResponse(
          {
            id: UUID.run,
            source_id: UUID.source,
            status: 'succeeded',
            fetched_count: 4,
            created_count: 3,
            duplicate_count: 1,
            failed_count: 0,
            error_code: null,
            error_message: null,
          },
          200,
        );
      }

      const rawIntel = {
        id: UUID.analysis,
        document_id: UUID.document,
        radar_id: UUID.radar,
        title: 'AI Governance Grant Call',
        canonical_url: 'https://grants.gov/call/1',
        summary: 'Summary text',
        category: 'policy',
        relevance: 92,
        importance: 88,
        novelty: 76,
        impact: 84,
        radar_score: '87.50',
        recommendation: 'must_read',
        reason: 'Direct match',
        status: 'completed',
        error_code: null,
        error_message: null,
        pipeline_version: 'v1',
        prompt_version: 'p1',
        provider: 'openai',
        model: 'gpt-4o-mini',
        bookmarked: true,
        created_at: '2026-10-20T00:00:00Z',
        updated_at: '2026-10-20T00:00:00Z',
      };
      if (url.startsWith('/api/v1/intelligence?')) {
        return jsonResponse({ items: [rawIntel], page: 1, page_size: 10, total: 1 }, 200);
      }
      if (url === `/api/v1/intelligence/${UUID.analysis}`) {
        return jsonResponse({ ...rawIntel, content: 'Full policy text', author: 'Commission', language: 'en', word_count: 320 }, 200);
      }

      const rawBookmark = {
        id: UUID.bookmark,
        document_id: UUID.document,
        note: 'Deadline soon',
        title: 'AI Governance Grant Call',
        canonical_url: 'https://grants.gov/call/1',
        analysis_id: UUID.analysis,
        radar_id: UUID.radar,
        summary: 'Summary text',
        category: 'policy',
        radar_score: '87.50',
        recommendation: 'must_read',
        created_at: '2026-10-20T00:00:00Z',
        updated_at: '2026-10-20T00:00:00Z',
      };
      if (url === '/api/v1/bookmarks?page=1&page_size=20') {
        return jsonResponse({ items: [rawBookmark], page: 1, page_size: 20, total: 1 }, 200);
      }
      if (url === '/api/v1/bookmarks' && method === 'POST') return jsonResponse(rawBookmark, 201);
      if (url === `/api/v1/bookmarks/${UUID.bookmark}` && method === 'PATCH') {
        return jsonResponse({ ...rawBookmark, note: null }, 200);
      }
      if (url === `/api/v1/bookmarks/${UUID.bookmark}` && method === 'DELETE') return jsonResponse(null, 204);
      if (url === '/api/v1/memory/search') {
        return jsonResponse(
          {
            items: [
              {
                analysis_id: UUID.analysis,
                document_id: UUID.document,
                radar_id: UUID.radar,
                title: 'AI Governance Grant Call',
                canonical_url: 'https://grants.gov/call/1',
                summary: 'Summary text',
                category: 'policy',
                radar_score: '87.50',
                recommendation: 'must_read',
                excerpt: 'Matching excerpt',
                similarity: '0.9125',
                occurred_at: '2026-10-20T00:00:00Z',
                bookmarked: true,
              },
            ],
            query: 'grant',
            top_k: 5,
          },
          200,
        );
      }

      const rawOpp = {
        id: UUID.opportunity,
        source_id: UUID.source,
        title: 'Horizon Europe Digital Grant',
        platform: 'EU Funding & Tenders',
        description: 'Open grant call for SMEs',
        budget_min: '150000.00',
        budget_max: '500000.50',
        currency: 'EUR',
        skills: ['policy', 'ai'],
        deadline: '2026-12-01T00:00:00Z',
        published_at: '2026-10-20T00:00:00Z',
        estimated_effort_hours: '40.5',
        delivery_type: 'grant',
        profile_version: 'v1',
        source_url: 'https://ec.europa.eu/info/funding-tenders/example',
        status: 'active',
        created_at: '2026-10-20T00:00:00Z',
        updated_at: '2026-10-20T00:00:00Z',
        score: {
          id: UUID.score,
          radar_id: UUID.radar,
          score_version: 'v1',
          hard_filter_passed: true,
          disqualifiers: [],
          fit: 90,
          expected_value: 85,
          completion_probability: 75,
          effort_efficiency: 80,
          time_to_delivery: 70,
          competition: 45,
          ambiguity: 20,
          risk: 15,
          overall_score: '84.25',
          recommendation: 'act_now',
          reason: 'High alignment and clear deadline',
          scored_at: '2026-10-20T00:00:00Z',
        },
      };
      if (url.startsWith('/api/v1/opportunities?')) {
        return jsonResponse({ items: [rawOpp], page: 1, page_size: 10, total: 1 }, 200);
      }
      if (url === `/api/v1/opportunities/${UUID.opportunity}`) return jsonResponse(rawOpp, 200);
      if (url === `/api/v1/opportunities/${UUID.opportunity}/action-payload`) {
        return jsonResponse(
          {
            opportunity_id: UUID.opportunity,
            payload_version: 'v1',
            payload: { requires_human_approval: true, checklist: ['Verify eligibility'] },
            payload_hash: 'sha256:abc',
            generated_at: '2026-10-20T00:00:00Z',
          },
          200,
        );
      }

      const rawNotif = {
        id: UUID.notification,
        kind: 'opportunity',
        analysis_id: null,
        opportunity_id: UUID.opportunity,
        title: 'Urgent grant alert',
        content: 'Deadline approaching',
        priority: 'high',
        reason: 'Score above threshold',
        url: 'https://ec.europa.eu/info/funding-tenders/example',
        status: 'unread',
        created_at: '2026-10-20T00:00:00Z',
        read_at: null,
      };
      if (url.startsWith('/api/v1/notifications?')) {
        return jsonResponse({ items: [rawNotif], page: 1, page_size: 10, total: 1 }, 200);
      }
      if (url === `/api/v1/notifications/${UUID.notification}/read`) {
        return jsonResponse({ ...rawNotif, status: 'read', read_at: '2026-10-20T01:00:00Z' }, 200);
      }
      if (url === '/api/v1/notifications/read-all') {
        return jsonResponse({ updated_count: 3, read_at: '2026-10-20T01:05:00Z' }, 200);
      }

      return jsonResponse({}, 404);
    });

    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    const createdRadar = await api.createRadar({ name: ' EU Policy & Grants ', goal: ' Track calls ', radarType: 'policy' });
    expect(createdRadar.notificationThreshold).toBe(75);
    expect((await api.radar(UUID.radar)).radarType).toBe('policy');
    expect(
      (await api.updateRadar(UUID.radar, {
        name: 'Updated Radar',
        goal: 'Track calls',
        radarType: 'policy',
        description: ' ',
        notificationThreshold: 80,
      })).notificationThreshold,
    ).toBe(80);
    expect((await api.pauseRadar(UUID.radar)).status).toBe('paused');
    expect((await api.resumeRadar(UUID.radar)).status).toBe('active');
    await api.deleteRadar(UUID.radar);

    const createdSource = await api.createSource({
      name: 'Grants.gov RSS',
      sourceType: 'rss',
      url: 'https://grants.gov/rss/feed.xml',
      pollIntervalMinutes: 60,
      sourceFamily: 'opportunity',
    });
    expect(createdSource.sourceFamily).toBe('opportunity');
    expect(seen.find(item => item.url === '/api/v1/sources' && item.method === 'POST')?.body).toEqual({
      name: 'Grants.gov RSS',
      source_type: 'rss',
      url: 'https://grants.gov/rss/feed.xml',
      poll_interval_minutes: 60,
      source_family: 'opportunity',
    });
    expect((await api.sources()).items[0]?.normalizedUrl).toBe('https://grants.gov/rss/feed.xml');
    expect((await api.radarSources(UUID.radar)).total).toBe(1);
    await api.bindSource(UUID.radar, UUID.source);
    await api.unbindSource(UUID.radar, UUID.source);

    const queued = await api.collectSource(UUID.source, UUID.idempotency);
    expect(queued).toEqual({ runId: UUID.run, status: 'queued' });
    expect(seen.find(item => item.url.endsWith('/collect'))?.idempotencyKey).toBe(UUID.idempotency);
    const run = await api.collectionRun(UUID.run, UUID.source);
    expect(run).toMatchObject({ id: UUID.run, sourceId: UUID.source, fetchedCount: 4, createdCount: 3 });

    const intelPage = await api.intelligence({
      page: 1,
      pageSize: 10,
      radarId: UUID.radar,
      status: 'completed',
      recommendation: 'must_read',
      category: 'policy',
      minScore: 70,
    });
    expect(intelPage.items[0]?.radarScore).toBe(87.5);
    const intelDetail = await api.intelligenceDetail(UUID.analysis, UUID.radar);
    expect(intelDetail.wordCount).toBe(320);

    expect((await api.bookmarks()).items[0]?.documentId).toBe(UUID.document);
    expect((await api.createBookmark({ documentId: UUID.document, note: ' Deadline soon ' })).radarScore).toBe(87.5);
    expect((await api.updateBookmark(UUID.bookmark, null)).note).toBeNull();
    await api.deleteBookmark(UUID.bookmark);

    const search = await api.searchMemory({
      query: ' grant ',
      topK: 5,
      radarId: UUID.radar,
      dateFrom: '2026-10-01T00:00:00Z',
      dateTo: '2026-10-21T00:00:00+08:00',
      bookmarkedOnly: true,
    });
    expect(search.topK).toBe(5);
    expect(search.items[0]?.similarity).toBe(0.9125);

    const oppPage = await api.opportunities({
      page: 1,
      pageSize: 10,
      radarId: UUID.radar,
      status: 'active',
      recommendation: 'act_now',
      minScore: 75,
      currency: 'EUR',
      deadline: '2026-12-01T00:00:00Z',
    });
    expect(oppPage.items[0]).toMatchObject({
      budgetMin: 150000,
      budgetMax: 500000.5,
      estimatedEffortHours: 40.5,
      sourceUrl: 'https://ec.europa.eu/info/funding-tenders/example',
    });
    expect(oppPage.items[0]?.score?.overallScore).toBe(84.25);
    expect((await api.opportunity(UUID.opportunity)).deliveryType).toBe('grant');

    const payload = await api.actionPayload(UUID.opportunity);
    expect(payload).toMatchObject({
      opportunityId: UUID.opportunity,
      payloadVersion: 'v1',
      payloadHash: 'sha256:abc',
    });

    const notifs = await api.notifications({ page: 1, pageSize: 10, status: 'unread', priority: 'high' });
    expect(notifs.items[0]?.opportunityId).toBe(UUID.opportunity);
    expect((await api.readNotification(UUID.notification)).status).toBe('read');
    expect(await api.readAllNotifications()).toEqual({ updatedCount: 3, readAt: '2026-10-20T01:05:00Z' });
  });

  it('rejects action payloads missing requires_human_approval=true and unsafe collect Location headers', async () => {
    const storage = memoryStorage();
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth(), 200);
      if (url.endsWith('/action-payload')) {
        return jsonResponse(
          {
            opportunity_id: UUID.opportunity,
            payload_version: 'v1',
            payload: { requires_human_approval: false },
            payload_hash: 'sha256:bad',
            generated_at: '2026-10-20T00:00:00Z',
          },
          200,
        );
      }
      if (url.endsWith('/collect')) {
        return jsonResponse(
          { run_id: UUID.run, status: 'queued' },
          202,
          { Location: 'https://evil.example/collection-runs/1' },
        );
      }
      return jsonResponse({}, 404);
    });
    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    await expect(api.actionPayload(UUID.opportunity)).rejects.toMatchObject({ kind: 'invalid_response' });
    await expect(api.collectSource(UUID.source, UUID.idempotency)).rejects.toMatchObject({ kind: 'invalid_response' });
  });
});

describe('Wave 2 preset catalog & webhook settings endpoints', () => {
  it('lists and filters bilingual presets and applies a preset with exact snake_case <-> camelCase mapping', async () => {
    const storage = memoryStorage();
    const calls: Array<{ method: string; url: string; body?: unknown }> = [];
    const rawPreset = {
      id: 'cn-central-provincial-policy',
      name_zh: '中国中央与省级产业政策雷达',
      name_en: 'China Central & Provincial Policy Radar',
      description_zh: '监控国务院、工信部与重点省份补贴政策。',
      description_en: 'Monitor Chinese central/provincial subsidies.',
      region: 'cn',
      language: 'zh',
      radar_type: 'policy',
      categories: ['industrial_policy', 'subsidy'],
      keywords: ['产业补贴', '专精特新'],
      sources: [
        {
          id: 'cn-gov-policy-library',
          name_zh: '中国政府网中央最新政策库',
          name_en: 'State Council Central Policy Library',
          url: 'https://www.gov.cn/zhengce/zuixin/',
          source_type: 'url',
          source_family: 'policy',
          region: 'cn',
          language: 'zh',
          poll_interval_minutes: 60,
        },
      ],
    };

    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ method, url, body });
      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth(), 200);
      if (url === '/api/v1/presets?region=cn&language=zh' && method === 'GET') {
        return jsonResponse({ items: [rawPreset], total: 1 }, 200);
      }
      if (url === '/api/v1/presets/cn-central-provincial-policy/apply' && method === 'POST') {
        return jsonResponse(
          {
            preset_id: 'cn-central-provincial-policy',
            radar_id: UUID.radar,
            radar_name: '中国中央与省级产业政策雷达',
            sources_created: 2,
            sources_reused: 1,
            sources_bound: 3,
          },
          201,
        );
      }
      if (url === '/api/v1/presets/unknown-preset/apply' && method === 'POST') {
        return jsonResponse(
          { error: { code: 'preset_not_found', message: 'Preset not found', details: {}, request_id: 'req-404' } },
          404,
        );
      }
      return jsonResponse({}, 404);
    });

    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    const catalog = await api.presets({ region: 'cn', language: 'zh' });
    expect(catalog.total).toBe(1);
    expect(catalog.items[0]).toMatchObject({
      id: 'cn-central-provincial-policy',
      nameZh: '中国中央与省级产业政策雷达',
      nameEn: 'China Central & Provincial Policy Radar',
      radarType: 'policy',
      region: 'cn',
      language: 'zh',
    });
    expect(catalog.items[0]?.sources[0]).toEqual({
      id: 'cn-gov-policy-library',
      nameZh: '中国政府网中央最新政策库',
      nameEn: 'State Council Central Policy Library',
      url: 'https://www.gov.cn/zhengce/zuixin/',
      sourceType: 'url',
      sourceFamily: 'policy',
      region: 'cn',
      language: 'zh',
      pollIntervalMinutes: 60,
    });

    const applied = await api.applyPreset('cn-central-provincial-policy', 'bilingual');
    expect(applied).toEqual({
      presetId: 'cn-central-provincial-policy',
      radarId: UUID.radar,
      radarName: '中国中央与省级产业政策雷达',
      sourcesCreated: 2,
      sourcesReused: 1,
      sourcesBound: 3,
    });
    expect(calls.find(c => c.url.endsWith('/apply'))?.body).toEqual({ language: 'bilingual' });

    await expect(api.applyPreset('unknown-preset', 'zh')).rejects.toMatchObject({
      kind: 'api',
      status: 404,
      code: 'preset_not_found',
      requestId: 'req-404',
    });

    const beforeBadId = calls.length;
    await expect(api.applyPreset('../escape', 'bilingual')).rejects.toMatchObject({ kind: 'invalid_input' });
    await expect(api.applyPreset('bad?x=1', 'bilingual')).rejects.toMatchObject({ kind: 'invalid_input' });
    expect(calls.length).toBe(beforeBadId);
  });

  it('manages masked webhook config, URL validation, test alert, and delete cleanly', async () => {
    const storage = memoryStorage();
    const calls: Array<{ method: string; url: string; body?: unknown }> = [];
    let configured = false;

    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? 'GET';
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ method, url, body });
      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth(), 200);
      if (url === '/api/v1/webhooks/config' && method === 'GET') {
        return jsonResponse(
          configured
            ? {
                configured: true,
                provider: 'feishu',
                masked_target: 'https://open.feishu.cn/...abcd',
                language: 'bilingual',
                enabled: true,
                min_score: 80,
                daily_digest_enabled: true,
                last_sent_at: '2026-11-23T08:00:00Z',
                last_error_code: null,
              }
            : {
                configured: false,
                provider: null,
                masked_target: null,
                language: 'bilingual',
                enabled: true,
                min_score: 75,
                daily_digest_enabled: true,
                last_sent_at: null,
                last_error_code: null,
              },
          200,
        );
      }
      if (url === '/api/v1/webhooks/config' && method === 'PUT') {
        configured = true;
        return jsonResponse(
          {
            configured: true,
            provider: body.provider,
            masked_target: 'https://open.feishu.cn/...abcd',
            language: body.language,
            enabled: body.enabled,
            min_score: body.min_score,
            daily_digest_enabled: body.daily_digest_enabled,
            last_sent_at: null,
            last_error_code: null,
          },
          200,
        );
      }
      if (url === '/api/v1/webhooks/test' && method === 'POST') {
        return jsonResponse({ delivered: true, provider: 'feishu', status_code: 200, error_code: null }, 200);
      }
      if (url === '/api/v1/webhooks/config' && method === 'DELETE') {
        configured = false;
        return jsonResponse(null, 204);
      }
      return jsonResponse({}, 404);
    });

    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    const initial = await api.webhookConfig();
    expect(initial).toMatchObject({ configured: false, provider: null, maskedTarget: null, minScore: 75 });

    const saved = await api.saveWebhookConfig({
      provider: 'feishu',
      webhookUrl: 'https://open.feishu.cn/open-apis/bot/v2/hook/secret-abcd',
      language: 'bilingual',
      enabled: true,
      minScore: 80,
      dailyDigestEnabled: true,
    });
    expect(saved).toMatchObject({
      configured: true,
      provider: 'feishu',
      maskedTarget: 'https://open.feishu.cn/...abcd',
      minScore: 80,
      dailyDigestEnabled: true,
    });
    expect(calls.find(c => c.method === 'PUT')?.body).toEqual({
      provider: 'feishu',
      webhook_url: 'https://open.feishu.cn/open-apis/bot/v2/hook/secret-abcd',
      language: 'bilingual',
      enabled: true,
      min_score: 80,
      daily_digest_enabled: true,
    });

    // Updating settings without passing webhookUrl omits webhook_url cleanly.
    await api.saveWebhookConfig({
      provider: 'feishu',
      language: 'zh',
      enabled: false,
      minScore: 85,
      dailyDigestEnabled: false,
    });
    const secondPut = calls.filter(c => c.method === 'PUT')[1]?.body as Record<string, unknown>;
    expect(secondPut).toEqual({
      provider: 'feishu',
      language: 'zh',
      enabled: false,
      min_score: 85,
      daily_digest_enabled: false,
    });
    expect('webhook_url' in secondPut).toBe(false);

    const tested = await api.testWebhook();
    expect(tested).toEqual({ delivered: true, provider: 'feishu', statusCode: 200, errorCode: null });

    await api.deleteWebhookConfig();
    expect((await api.webhookConfig()).configured).toBe(false);

    const beforeInvalid = calls.length;
    await expect(
      api.saveWebhookConfig({
        provider: 'feishu',
        webhookUrl: 'http://insecure.example.com/hook',
        language: 'bilingual',
        enabled: true,
        minScore: 75,
        dailyDigestEnabled: true,
      }),
    ).rejects.toMatchObject({ kind: 'invalid_input' });
    await expect(
      api.saveWebhookConfig({
        provider: 'feishu',
        webhookUrl: 'https://user:pass@open.feishu.cn/hook',
        language: 'bilingual',
        enabled: true,
        minScore: 75,
        dailyDigestEnabled: true,
      }),
    ).rejects.toMatchObject({ kind: 'invalid_input' });
    await expect(
      api.saveWebhookConfig({
        provider: 'feishu',
        language: 'bilingual',
        enabled: true,
        minScore: 105,
        dailyDigestEnabled: true,
      }),
    ).rejects.toMatchObject({ kind: 'invalid_input' });
    expect(calls.length).toBe(beforeInvalid);
  });

  it('returns graceful web_only_feature error in Tauri mode without invoking nonexistent Rust commands', async () => {
    vi.stubGlobal('window', { __TAURI_INTERNALS__: {}, location: { origin: 'http://tauri.localhost' } });

    await expect(desktopApi.presets()).rejects.toMatchObject({ kind: 'web_only_feature', code: 'web_only_feature' });
    await expect(desktopApi.applyPreset('cn-central-provincial-policy')).rejects.toMatchObject({
      kind: 'web_only_feature',
    });
    await expect(desktopApi.webhookConfig()).rejects.toMatchObject({ kind: 'web_only_feature' });
    await expect(
      desktopApi.saveWebhookConfig({
        provider: 'feishu',
        language: 'bilingual',
        enabled: true,
        minScore: 75,
        dailyDigestEnabled: true,
      }),
    ).rejects.toMatchObject({ kind: 'web_only_feature' });
    await expect(desktopApi.deleteWebhookConfig()).rejects.toMatchObject({ kind: 'web_only_feature' });
    await expect(desktopApi.testWebhook()).rejects.toMatchObject({ kind: 'web_only_feature' });
    expect(invoke).not.toHaveBeenCalled();
  });

  it('serializes deadline_after in Web mode, rejects invalid windows, and forwards deadlineAfter in Tauri mode', async () => {
    const storage = memoryStorage();
    const seenUrls: string[] = [];
    const fetchMock = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      seenUrls.push(url);
      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth(), 200);
      if (url.startsWith('/api/v1/opportunities?')) {
        return jsonResponse({ items: [], page: 1, page_size: 10, total: 0 }, 200);
      }
      return jsonResponse({}, 404);
    });

    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    await api.opportunities({
      page: 1,
      pageSize: 10,
      status: 'active',
      deadlineAfter: '2026-11-23T00:00:00Z',
      deadline: '2026-11-30T00:00:00Z',
    });
    const lastUrl = new URL(`http://127.0.0.1${seenUrls.at(-1)}`);
    expect(lastUrl.pathname).toBe('/api/v1/opportunities');
    expect(lastUrl.searchParams.get('status')).toBe('active');
    expect(lastUrl.searchParams.get('deadline_after')).toBe('2026-11-23T00:00:00Z');
    expect(lastUrl.searchParams.get('deadline')).toBe('2026-11-30T00:00:00Z');

    const beforeInvalid = seenUrls.length;
    await expect(
      api.opportunities({
        page: 1,
        pageSize: 10,
        status: 'active',
        deadlineAfter: '2026-11-23T00:00:00',
        deadline: '2026-11-30T00:00:00Z',
      }),
    ).rejects.toMatchObject({ kind: 'invalid_input' });
    await expect(
      api.opportunities({
        page: 1,
        pageSize: 10,
        status: 'active',
        deadlineAfter: '2026-12-01T00:00:00Z',
        deadline: '2026-11-30T00:00:00Z',
      }),
    ).rejects.toMatchObject({ kind: 'invalid_input' });
    expect(seenUrls.length).toBe(beforeInvalid);

    vi.stubGlobal('window', { __TAURI_INTERNALS__: {}, location: { origin: 'http://tauri.localhost' } });
    vi.mocked(invoke).mockResolvedValueOnce({ items: [], page: 1, pageSize: 10, total: 0 });
    await desktopApi.opportunities({
      page: 1,
      pageSize: 10,
      radarId: null,
      status: 'active',
      recommendation: null,
      minScore: null,
      currency: null,
      deadline: '2026-11-30T00:00:00Z',
      deadlineAfter: '2026-11-23T00:00:00Z',
    });
    expect(invoke).toHaveBeenCalledWith('opportunities_list', {
      input: {
        page: 1,
        pageSize: 10,
        radarId: null,
        status: 'active',
        recommendation: null,
        minScore: null,
        currency: null,
        deadline: '2026-11-30T00:00:00Z',
        deadlineAfter: '2026-11-23T00:00:00Z',
      },
    });
  });

  it('serializes score_state, maps opportunity scoring metadata, and exposes source runs and retry in Web mode', async () => {
    vi.stubGlobal('window', undefined);
    const storage = memoryStorage();
    const seenRequests: Array<{ method: string; url: string }> = [];
    const fetchMock = vi.fn<typeof fetch>(async (input, init) => {
      const url = String(input);
      seenRequests.push({ method: init?.method ?? 'GET', url });
      if (url.endsWith('/auth/login')) return jsonResponse(rawAuth(), 200);
      if (url.startsWith('/api/v1/opportunities?')) {
        return jsonResponse(
          {
            items: [],
            page: 1,
            page_size: 10,
            total: 0,
            scored_count: 20,
            unscored_count: 134,
            scoring_provider: 'fake',
          },
          200,
        );
      }
      if (url === `/api/v1/sources/${UUID.source}/runs?page=1&page_size=1`) {
        return jsonResponse(
          {
            items: [
              {
                id: UUID.run,
                source_id: UUID.source,
                status: 'partial',
                started_at: '2026-11-27T04:15:00Z',
                finished_at: '2026-11-27T04:15:02Z',
                fetched_count: 200,
                created_count: 154,
                duplicate_count: 0,
                failed_count: 46,
                analyzed_count: 20,
                scored_opportunity_count: 20,
                error_code: null,
                error_message: null,
                created_at: '2026-11-27T04:15:00Z',
                updated_at: '2026-11-27T04:15:02Z',
              },
            ],
            page: 1,
            page_size: 1,
            total: 1,
          },
          200,
        );
      }
      if (url === `/api/v1/collection-runs/${UUID.run}/retry`) {
        return jsonResponse({ run_id: UUID.run, status: 'queued' }, 202);
      }
      return jsonResponse({}, 404);
    });

    const api = createWebApi({ baseUrl: '/api/v1', fetchImpl: fetchMock, storage });
    await api.login('analyst@example.com', 'super-secret-password');

    const oppPage = await api.opportunities({
      page: 1,
      pageSize: 10,
      radarId: UUID.radar,
      scoreState: 'scored',
    });
    expect(oppPage.scoredCount).toBe(20);
    expect(oppPage.unscoredCount).toBe(134);
    expect(oppPage.scoringProvider).toBe('fake');
    const oppUrl = new URL(`http://127.0.0.1${seenRequests.at(-1)?.url}`);
    expect(oppUrl.searchParams.get('score_state')).toBe('scored');

    await expect(
      api.opportunities({
        page: 1,
        pageSize: 10,
        scoreState: 'invalid' as unknown as 'scored',
      }),
    ).rejects.toMatchObject({ kind: 'invalid_input' });

    const runs = await api.sourceRuns(UUID.source, 1, 1);
    expect(runs.items[0]).toMatchObject({
      id: UUID.run,
      status: 'partial',
      fetchedCount: 200,
      createdCount: 154,
      failedCount: 46,
      analyzedCount: 20,
      scoredOpportunityCount: 20,
      finishedAt: '2026-11-27T04:15:02Z',
    });

    const retried = await api.retryCollectionRun(UUID.run);
    expect(retried).toEqual({ runId: UUID.run, status: 'queued' });
    expect(seenRequests.at(-1)).toEqual({
      method: 'POST',
      url: `/api/v1/collection-runs/${UUID.run}/retry`,
    });
  });
});
