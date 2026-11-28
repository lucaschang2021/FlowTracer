import { invoke } from '@tauri-apps/api/core';
import type { ActionPayload, Bookmark, BookmarkCreateInput, BookmarkPage, MemorySearchInput, MemorySearchResult, NotificationItem, NotificationPage, NotificationQuery, NotificationReadAll, Opportunity, OpportunityPage, OpportunityQuery, PresetApplyResult, PresetCatalog, PresetLanguage, PresetQuery, WebhookConfig, WebhookConfigInput, WebhookTestResult } from './product';
import { hasStoredWebSession, webApi } from './web';

export { hasStoredWebSession };

export type BridgeError = {
  kind: string;
  message: string;
  status?: number;
  code?: string;
  requestId?: string;
};

export type BridgeStatus = { available: boolean; origin?: string; error?: BridgeError };
export type User = { id: string; email: string; displayName: string; isActive: boolean };
export type Session = { authenticated: boolean; user?: User };
export type RadarType = 'academic' | 'business' | 'technology' | 'market' | 'policy' | 'competitive' | 'custom' | 'opportunity';
export type ResourceStatus = 'active' | 'paused' | 'archived';
export type RadarRecord = {
  id: string;
  name: string;
  description?: string | null;
  goal: string;
  radarType: RadarType;
  categories: string[];
  keywords: string[];
  status: ResourceStatus;
  notificationThreshold: number;
};
export type RadarPage = { items: RadarRecord[]; page: number; pageSize: number; total: number };
export type RadarCreateInput = { name: string; goal: string; radarType: RadarType; description?: string };
export type RadarUpdateInput = { name: string; goal: string; radarType: RadarType; description: string | null; notificationThreshold: number };
export type SourceType = 'rss' | 'url' | 'api';
export type SourceFamily = 'policy' | 'academic' | 'finance' | 'corporate' | 'technology' | 'community' | 'event' | 'opportunity' | 'generic_web';
export type SourceRecord = { id: string; name: string; sourceType: SourceType; url: string; normalizedUrl: string; pollIntervalMinutes: number; status: ResourceStatus; sourceFamily?: SourceFamily };
export type SourcePage = { items: SourceRecord[]; page: number; pageSize: number; total: number };
export type SourceCreateInput = { name: string; sourceType: 'rss' | 'url'; url: string; pollIntervalMinutes: number; sourceFamily?: SourceFamily };
export type CollectionRunStatus = 'queued' | 'running' | 'succeeded' | 'partial' | 'failed';
export type CollectionQueued = { runId: string; status: CollectionRunStatus };
export type CollectionRun = {
  id: string;
  sourceId: string;
  status: CollectionRunStatus;
  startedAt?: string | null;
  finishedAt?: string | null;
  createdAt?: string | null;
  updatedAt?: string | null;
  fetchedCount: number;
  createdCount: number;
  duplicateCount: number;
  failedCount: number;
  analyzedCount?: number;
  scoredOpportunityCount?: number;
  errorCode?: string | null;
  errorMessage?: string | null;
};
export type CollectionRunPage = { items: CollectionRun[]; page: number; pageSize: number; total: number };
export type AnalysisStatus = 'pending' | 'running' | 'completed' | 'failed';
export type Recommendation = 'must_read' | 'read' | 'monitor' | 'archive';
export type IntelligenceQuery = { page: number; pageSize: number; radarId?: string | null; status?: AnalysisStatus | null; recommendation?: Recommendation | null; category?: string | null; minScore?: number | null };
export type IntelligenceItem = { id:string;documentId:string;radarId:string;title:string;canonicalUrl:string;summary?:string|null;category?:string|null;relevance?:number|null;importance?:number|null;novelty?:number|null;impact?:number|null;radarScore?:number|null;recommendation?:Recommendation|null;reason?:string|null;status:AnalysisStatus;errorCode?:string|null;errorMessage?:string|null;pipelineVersion:string;promptVersion:string;provider?:string|null;model?:string|null;bookmarked:boolean;createdAt:string;updatedAt:string };
export type IntelligencePage = { items:IntelligenceItem[];page:number;pageSize:number;total:number };
export type IntelligenceDetail = IntelligenceItem & { content:string;author?:string|null;language?:string|null;wordCount:number };

export const isDesktopBridge = () => typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window;
export const isWebMode = () => !isDesktopBridge();

function normalizeError(value: unknown): BridgeError {
  if (value && typeof value === 'object') {
    const candidate = value as Partial<BridgeError>;
    if (typeof candidate.kind === 'string' && typeof candidate.message === 'string') {
      return { kind: candidate.kind, message: candidate.message, status: candidate.status, code: candidate.code, requestId: candidate.requestId };
    }
  }
  return { kind: 'bridge_failure', message: 'The desktop bridge request failed.' };
}

async function call<T>(command: string, webCall: () => Promise<T>, args?: Record<string, unknown>): Promise<T> {
  if (!isDesktopBridge()) {
    try { return await webCall(); }
    catch (error) { throw normalizeError(error); }
  }
  try { return await invoke<T>(command, args); }
  catch (error) { throw normalizeError(error); }
}

async function callWebOnly<T>(webCall: () => Promise<T>): Promise<T> {
  if (isDesktopBridge()) {
    throw {
      kind: 'web_only_feature',
      code: 'web_only_feature',
      message: 'This SaaS feature is available in Web mode only.',
    } satisfies BridgeError;
  }
  try { return await webCall(); }
  catch (error) { throw normalizeError(error); }
}

export const desktopApi = {
  status: () => call<BridgeStatus>('bridge_status', () => webApi.status()),
  ready: () => call<{ ready: boolean }>('health_ready', () => webApi.ready()),
  login: (email: string, password: string) => call<Session>('auth_login', () => webApi.login(email, password), { input: { email, password } }),
  register: (email: string, password: string, displayName: string) => call<Session>('auth_register', () => webApi.register(email, password, displayName), { input: { email, password, displayName } }),
  refresh: () => call<Session>('auth_refresh', () => webApi.refresh()),
  logout: () => call<void>('auth_logout', () => webApi.logout()),
  me: () => call<User>('users_me', () => webApi.me()),
  radars: () => call<RadarPage>('radars_list', () => webApi.radars()),
  createRadar: (input: RadarCreateInput) => call<RadarRecord>('radars_create', () => webApi.createRadar(input), { input }),
  radar: (radarId: string) => call<RadarRecord>('radars_get', () => webApi.radar(radarId), { radarId }),
  updateRadar: (radarId: string, input: RadarUpdateInput) => call<RadarRecord>('radars_update', () => webApi.updateRadar(radarId, input), { radarId, input }),
  pauseRadar: (radarId: string) => call<RadarRecord>('radars_pause', () => webApi.pauseRadar(radarId), { radarId }),
  resumeRadar: (radarId: string) => call<RadarRecord>('radars_resume', () => webApi.resumeRadar(radarId), { radarId }),
  deleteRadar: (radarId: string) => call<void>('radars_delete', () => webApi.deleteRadar(radarId), { radarId }),
  sources: (page = 1, pageSize = 20) => call<SourcePage>('sources_list', () => webApi.sources(page, pageSize), { page, pageSize }),
  radarSources: (radarId: string, page = 1, pageSize = 20) => call<SourcePage>('radar_sources_list', () => webApi.radarSources(radarId, page, pageSize), { radarId, page, pageSize }),
  createSource: (input: SourceCreateInput) => call<SourceRecord>(
    'sources_create',
    () => webApi.createSource(input),
    { input: { name: input.name, sourceType: input.sourceType, url: input.url, pollIntervalMinutes: input.pollIntervalMinutes } },
  ),
  bindSource: (radarId: string, sourceId: string) => call<void>('radar_sources_bind', () => webApi.bindSource(radarId, sourceId), { radarId, sourceId }),
  unbindSource: (radarId: string, sourceId: string) => call<void>('radar_sources_unbind', () => webApi.unbindSource(radarId, sourceId), { radarId, sourceId }),
  collectSource: (sourceId: string, idempotencyKey: string) => call<CollectionQueued>('sources_collect', () => webApi.collectSource(sourceId, idempotencyKey), { sourceId, idempotencyKey }),
  collectionRun: (runId: string, sourceId: string) => call<CollectionRun>('collection_runs_get', () => webApi.collectionRun(runId, sourceId), { runId, sourceId }),
  sourceRuns: (sourceId: string, page = 1, pageSize = 5) => callWebOnly<CollectionRunPage>(() => webApi.sourceRuns(sourceId, page, pageSize)),
  retryCollectionRun: (runId: string) => callWebOnly<CollectionQueued>(() => webApi.retryCollectionRun(runId)),
  intelligence: (input:IntelligenceQuery) => call<IntelligencePage>('intelligence_list', () => webApi.intelligence(input), { input }),
  intelligenceDetail: (analysisId:string, radarId:string) => call<IntelligenceDetail>('intelligence_get', () => webApi.intelligenceDetail(analysisId, radarId), { analysisId, radarId }),
  bookmarks: (page=1,pageSize=20) => call<BookmarkPage>('bookmarks_list', () => webApi.bookmarks(page, pageSize), { page, pageSize }),
  createBookmark: (input:BookmarkCreateInput) => call<Bookmark>('bookmarks_create', () => webApi.createBookmark(input), { input }),
  updateBookmark: (bookmarkId:string,note:string|null) => call<Bookmark>('bookmarks_update', () => webApi.updateBookmark(bookmarkId, note), { bookmarkId, input: { note } }),
  deleteBookmark: (bookmarkId:string) => call<void>('bookmarks_delete', () => webApi.deleteBookmark(bookmarkId), { bookmarkId }),
  searchMemory: (input:MemorySearchInput) => call<MemorySearchResult>('memory_search', () => webApi.searchMemory(input), { input }),
  opportunities: (input:OpportunityQuery) => call<OpportunityPage>(
    'opportunities_list',
    () => webApi.opportunities(input),
    {
      input: {
        page: input.page,
        pageSize: input.pageSize,
        ...(input.radarId !== undefined ? { radarId: input.radarId } : {}),
        ...(input.status !== undefined ? { status: input.status } : {}),
        ...(input.recommendation !== undefined ? { recommendation: input.recommendation } : {}),
        ...(input.minScore !== undefined ? { minScore: input.minScore } : {}),
        ...(input.currency !== undefined ? { currency: input.currency } : {}),
        ...(input.deadline !== undefined ? { deadline: input.deadline } : {}),
        ...(input.deadlineAfter !== undefined ? { deadlineAfter: input.deadlineAfter } : {}),
        ...(input.scoreState !== undefined ? { scoreState: input.scoreState } : {}),
      },
    },
  ),
  opportunity: (opportunityId:string) => call<Opportunity>('opportunities_get', () => webApi.opportunity(opportunityId), { opportunityId }),
  actionPayload: (opportunityId:string) => call<ActionPayload>('opportunities_action_payload', () => webApi.actionPayload(opportunityId), { opportunityId }),
  notifications: (input:NotificationQuery) => call<NotificationPage>('notifications_list', () => webApi.notifications(input), { input }),
  readNotification: (notificationId:string) => call<NotificationItem>('notifications_read', () => webApi.readNotification(notificationId), { notificationId }),
  readAllNotifications: () => call<NotificationReadAll>('notifications_read_all', () => webApi.readAllNotifications()),
  presets: (query?: PresetQuery) => callWebOnly<PresetCatalog>(() => webApi.presets(query)),
  applyPreset: (presetId: string, language: PresetLanguage = 'bilingual') => callWebOnly<PresetApplyResult>(() => webApi.applyPreset(presetId, language)),
  webhookConfig: () => callWebOnly<WebhookConfig>(() => webApi.webhookConfig()),
  saveWebhookConfig: (input: WebhookConfigInput) => callWebOnly<WebhookConfig>(() => webApi.saveWebhookConfig(input)),
  deleteWebhookConfig: () => callWebOnly<void>(() => webApi.deleteWebhookConfig()),
  testWebhook: () => callWebOnly<WebhookTestResult>(() => webApi.testWebhook()),
};

export const errorMessage = (error: unknown) => normalizeError(error);
