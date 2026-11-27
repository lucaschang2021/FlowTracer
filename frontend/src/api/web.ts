import type {
  AnalysisStatus,
  BridgeError,
  BridgeStatus,
  CollectionQueued,
  CollectionRun,
  CollectionRunPage,
  CollectionRunStatus,
  IntelligenceDetail,
  IntelligenceItem,
  IntelligencePage,
  IntelligenceQuery,
  RadarCreateInput,
  RadarPage,
  RadarRecord,
  RadarType,
  RadarUpdateInput,
  Recommendation,
  ResourceStatus,
  Session,
  SourceCreateInput,
  SourceFamily,
  SourcePage,
  SourceRecord,
  SourceType,
  User,
} from './desktop';
import type {
  ActionPayload,
  Bookmark,
  BookmarkCreateInput,
  BookmarkPage,
  MemorySearchInput,
  MemorySearchItem,
  MemorySearchResult,
  NotificationItem,
  NotificationKind,
  NotificationPage,
  NotificationPriority,
  NotificationQuery,
  NotificationReadAll,
  NotificationStatus,
  Opportunity,
  OpportunityPage,
  OpportunityQuery,
  OpportunityRecommendation,
  OpportunityScore,
  OpportunityScoreState,
  OpportunityStatus,
  ScoringProvider,
  PresetApplyResult,
  PresetCatalog,
  PresetCatalogItem,
  PresetLanguage,
  PresetQuery,
  PresetRegion,
  PresetSourceItem,
  WebhookConfig,
  WebhookConfigInput,
  WebhookProvider,
  WebhookTestResult,
} from './product';

export const WEB_REFRESH_STORAGE_KEY = 'flowtracer.web.refresh_token.v1';

const DEFAULT_BASE_URL = '/api/v1';
const REQUEST_LIMIT = 256 * 1024;
const RESPONSE_LIMIT = 2 * 1024 * 1024;
const DEFAULT_TIMEOUT_MS = 15_000;
const PROBE_TIMEOUT_MS = 5_000;
const CANONICAL_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CURRENCY_CODE = /^[A-Z]{3}$/;

const RADAR_TYPES = new Set<RadarType>([
  'academic',
  'business',
  'technology',
  'market',
  'policy',
  'competitive',
  'custom',
  'opportunity',
]);
const RESOURCE_STATUSES = new Set<ResourceStatus>(['active', 'paused', 'archived']);
const SOURCE_TYPES = new Set<SourceType>(['rss', 'url', 'api']);
const SOURCE_FAMILIES = new Set<SourceFamily>([
  'policy',
  'academic',
  'finance',
  'corporate',
  'technology',
  'community',
  'event',
  'opportunity',
  'generic_web',
]);
const COLLECTION_STATUSES = new Set<CollectionRunStatus>([
  'queued',
  'running',
  'succeeded',
  'partial',
  'failed',
]);
const ANALYSIS_STATUSES = new Set<AnalysisStatus>(['pending', 'running', 'completed', 'failed']);
const RECOMMENDATIONS = new Set<Recommendation>(['must_read', 'read', 'monitor', 'archive']);
const OPPORTUNITY_STATUSES = new Set<OpportunityStatus>(['active', 'expired', 'removed', 'rejected']);
const OPPORTUNITY_RECOMMENDATIONS = new Set<OpportunityRecommendation>([
  'act_now',
  'review',
  'watch',
  'dismiss',
]);
const OPPORTUNITY_SCORE_STATES = new Set<OpportunityScoreState>(['scored', 'unscored']);
const SCORING_PROVIDERS = new Set<ScoringProvider>(['fake', 'openai_compatible']);
const NOTIFICATION_STATUSES = new Set<NotificationStatus>(['unread', 'read']);
const NOTIFICATION_PRIORITIES = new Set<NotificationPriority>(['normal', 'high', 'critical']);
const NOTIFICATION_KINDS = new Set<NotificationKind>(['intelligence', 'opportunity']);
const PRESET_REGIONS = new Set<PresetRegion>(['global', 'us', 'eu', 'un', 'cn']);
const PRESET_LANGUAGES = new Set<PresetLanguage>(['zh', 'en', 'bilingual']);
const WEBHOOK_PROVIDERS = new Set<WebhookProvider>(['feishu', 'dingtalk', 'wecom', 'slack', 'discord', 'generic']);
const PRESET_ID_PATTERN = /^[a-z0-9][a-z0-9_-]{0,79}$/;

type RawUser = {
  id: string;
  email: string;
  display_name: string;
  is_active: boolean;
};

type RawTokenResponse = {
  access_token: string;
  refresh_token: string;
};

type RawAuthResponse = {
  user: RawUser;
  tokens: RawTokenResponse;
};

type RawRefreshResponse = {
  tokens: RawTokenResponse;
};

type RawRadar = {
  id: string;
  name: string;
  description?: string | null;
  goal: string;
  radar_type: RadarType;
  categories: string[];
  keywords: string[];
  status: ResourceStatus;
  notification_threshold: number;
};

type RawPage<T> = {
  items: T[];
  page: number;
  page_size: number;
  total: number;
};

type RawSource = {
  id: string;
  name: string;
  source_type: SourceType;
  url: string;
  normalized_url: string;
  poll_interval_minutes: number;
  status: ResourceStatus;
  source_family?: SourceFamily;
};

type RawCollectionQueued = {
  run_id: string;
  status: CollectionRunStatus;
};

type RawCollectionRun = {
  id: string;
  source_id: string;
  status: CollectionRunStatus;
  started_at?: string | null;
  finished_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  fetched_count: number;
  created_count: number;
  duplicate_count: number;
  failed_count: number;
  analyzed_count?: number;
  scored_opportunity_count?: number;
  error_code?: string | null;
  error_message?: string | null;
};

type RawIntelligence = {
  id: string;
  document_id: string;
  radar_id: string;
  title: string;
  canonical_url: string;
  summary?: string | null;
  category?: string | null;
  relevance?: number | null;
  importance?: number | null;
  novelty?: number | null;
  impact?: number | null;
  radar_score?: string | number | null;
  recommendation?: Recommendation | null;
  reason?: string | null;
  status: AnalysisStatus;
  error_code?: string | null;
  error_message?: string | null;
  pipeline_version: string;
  prompt_version: string;
  provider?: string | null;
  model?: string | null;
  bookmarked: boolean;
  created_at: string;
  updated_at: string;
};

type RawIntelligenceDetail = RawIntelligence & {
  content: string;
  author?: string | null;
  language?: string | null;
  word_count: number;
};

type RawBookmark = {
  id: string;
  document_id: string;
  note: string | null;
  title: string;
  canonical_url: string;
  analysis_id: string | null;
  radar_id: string | null;
  summary: string | null;
  category: string | null;
  radar_score: string | number | null;
  recommendation: Recommendation | null;
  created_at: string;
  updated_at: string;
};

type RawMemorySearchItem = {
  analysis_id: string;
  document_id: string;
  radar_id: string;
  title: string;
  canonical_url: string;
  summary: string | null;
  category: string | null;
  radar_score: string | number | null;
  recommendation: Recommendation | null;
  excerpt: string;
  similarity: string | number;
  occurred_at: string;
  bookmarked: boolean;
};

type RawMemorySearchResponse = {
  items: RawMemorySearchItem[];
  query: string;
  top_k: number;
};

type RawOpportunityScore = {
  id: string;
  radar_id: string;
  score_version: string;
  hard_filter_passed: boolean;
  disqualifiers: unknown[];
  fit: number | null;
  expected_value: number | null;
  completion_probability: number | null;
  effort_efficiency: number | null;
  time_to_delivery: number | null;
  competition: number | null;
  ambiguity: number | null;
  risk: number | null;
  overall_score: string | number | null;
  recommendation: OpportunityRecommendation;
  reason: string;
  scored_at: string;
};

type RawOpportunity = {
  id: string;
  source_id: string;
  title: string;
  platform: string | null;
  description: string;
  budget_min: string | number | null;
  budget_max: string | number | null;
  currency: string | null;
  skills: unknown[];
  deadline: string | null;
  published_at: string | null;
  estimated_effort_hours: string | number | null;
  delivery_type: string | null;
  profile_version: string;
  source_url: string;
  status: OpportunityStatus;
  created_at: string;
  updated_at: string;
  score: RawOpportunityScore | null;
};

type RawOpportunityPage = RawPage<RawOpportunity> & {
  scored_count?: number;
  unscored_count?: number;
  scoring_provider?: ScoringProvider;
};

type RawActionPayload = {
  opportunity_id: string;
  payload_version: string;
  payload: Record<string, unknown>;
  payload_hash: string;
  generated_at: string;
};

type RawNotification = {
  id: string;
  kind: NotificationKind;
  analysis_id: string | null;
  opportunity_id: string | null;
  title: string;
  content: string;
  priority: NotificationPriority;
  reason: string;
  url: string | null;
  status: NotificationStatus;
  created_at: string;
  read_at: string | null;
};

type RawNotificationReadAll = {
  updated_count: number;
  read_at: string;
};

type RawPresetSource = {
  id: string;
  name_zh: string;
  name_en: string;
  url: string;
  source_type: 'rss' | 'url';
  source_family: SourceFamily;
  region: PresetRegion;
  language: PresetLanguage;
  poll_interval_minutes: number;
};

type RawPresetItem = {
  id: string;
  name_zh: string;
  name_en: string;
  description_zh: string;
  description_en: string;
  region: PresetRegion;
  language: PresetLanguage;
  radar_type: RadarType;
  categories: string[];
  keywords: string[];
  sources: RawPresetSource[];
};

type RawPresetCatalog = {
  items: RawPresetItem[];
  total: number;
};

type RawPresetApplyResult = {
  preset_id: string;
  radar_id: string;
  radar_name: string;
  sources_created: number;
  sources_reused: number;
  sources_bound: number;
};

type RawWebhookConfig = {
  configured: boolean;
  provider: WebhookProvider | null;
  masked_target: string | null;
  language: PresetLanguage;
  enabled: boolean;
  min_score: number;
  daily_digest_enabled: boolean;
  last_sent_at: string | null;
  last_error_code: string | null;
};

type RawWebhookTestResult = {
  delivered: boolean;
  provider: WebhookProvider;
  status_code: number | null;
  error_code: string | null;
};

type HttpResult = {
  status: number;
  ok: boolean;
  bodyText: string;
  contentType: string;
  location: string | null;
};

export type WebApiOptions = {
  baseUrl?: string;
  explicitBaseUrl?: boolean;
  fetchImpl?: typeof fetch;
  storage?: Storage | null;
  timeoutMs?: number;
  probeTimeoutMs?: number;
};

function localError(
  kind: string,
  message: string,
  extra?: Partial<Pick<BridgeError, 'status' | 'code' | 'requestId'>>,
): BridgeError {
  return {
    kind,
    message,
    ...(extra?.status !== undefined ? { status: extra.status } : {}),
    ...(extra?.code !== undefined ? { code: extra.code } : {}),
    ...(extra?.requestId !== undefined ? { requestId: extra.requestId } : {}),
  };
}

function isBridgeError(value: unknown): value is BridgeError {
  return (
    Boolean(value) &&
    typeof value === 'object' &&
    typeof (value as Partial<BridgeError>).kind === 'string' &&
    typeof (value as Partial<BridgeError>).message === 'string'
  );
}

function configuredEnvBaseUrl(): string {
  const raw = import.meta.env?.VITE_API_BASE_URL;
  return typeof raw === 'string' ? raw.trim() : '';
}

function normalizeBaseUrl(raw: string): { baseUrl: string; basePath: string; isRelative: boolean } {
  const trimmed = raw.trim().replace(/\/+$/, '');
  if (!trimmed) {
    return { baseUrl: DEFAULT_BASE_URL, basePath: DEFAULT_BASE_URL, isRelative: true };
  }
  if (trimmed.startsWith('/')) {
    if (trimmed.startsWith('//')) {
      throw localError('origin_denied', 'API base URL must not be protocol-relative.');
    }
    return { baseUrl: trimmed, basePath: trimmed, isRelative: true };
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw localError('origin_denied', 'API base URL is invalid.');
  }
  if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || parsed.username || parsed.password || parsed.search || parsed.hash) {
    throw localError('origin_denied', 'API base URL must be an HTTP(S) origin without credentials.');
  }
  const normalizedPath = parsed.pathname.replace(/\/+$/, '');
  return {
    baseUrl: `${parsed.origin}${normalizedPath}`,
    basePath: normalizedPath || '',
    isRelative: false,
  };
}

function parseEnvelope(text: string): { code: string; message: string; requestId: string } | null {
  if (!text) return null;
  try {
    const parsed = JSON.parse(text) as { error?: { code?: unknown; message?: unknown; request_id?: unknown } };
    const err = parsed?.error;
    if (
      err &&
      typeof err === 'object' &&
      typeof err.code === 'string' &&
      typeof err.message === 'string' &&
      typeof err.request_id === 'string'
    ) {
      return { code: err.code, message: err.message, requestId: err.request_id };
    }
  } catch {
    return null;
  }
  return null;
}

function remoteError(response: HttpResult): BridgeError {
  const envelope = parseEnvelope(response.bodyText);
  if (envelope) {
    return localError('api', envelope.message, {
      status: response.status,
      code: envelope.code,
      requestId: envelope.requestId,
    });
  }
  return localError('http', 'Backend request failed', { status: response.status });
}

function parseJson<T>(response: HttpResult): T {
  try {
    return JSON.parse(response.bodyText) as T;
  } catch {
    throw localError('invalid_response', 'Backend returned an invalid response', { status: response.status });
  }
}

function canonicalUuid(value: string, label = 'Identity'): string {
  if (typeof value !== 'string' || !CANONICAL_UUID.test(value)) {
    throw localError('invalid_input', `${label} must be a canonical UUID`);
  }
  return value;
}

function validatePagination(page: number, pageSize: number): [number, number] {
  if (!Number.isInteger(page) || page < 1 || !Number.isInteger(pageSize) || pageSize < 1 || pageSize > 100) {
    throw localError('invalid_input', 'Pagination is outside the frozen contract');
  }
  return [page, pageSize];
}

function pageOk(
  page: number,
  pageSize: number,
  total: number,
  length: number,
  expectedPage: number,
  expectedSize: number,
): boolean {
  return (
    Number.isInteger(page) &&
    Number.isInteger(pageSize) &&
    Number.isInteger(total) &&
    page === expectedPage &&
    pageSize === expectedSize &&
    total >= 0 &&
    length <= expectedSize &&
    length <= total
  );
}

function validDatetime(value: string): boolean {
  if (typeof value !== 'string' || value.length > 64) return false;
  const tIndex = value.indexOf('T');
  if (tIndex < 1) return false;
  if (!Number.isFinite(Date.parse(value))) return false;
  return value.endsWith('Z') || value.lastIndexOf('+') > tIndex || value.lastIndexOf('-') > tIndex;
}

function parseFiniteDecimal(value: string | number, label: string): number {
  const parsed = typeof value === 'number' ? value : typeof value === 'string' && value.trim() !== '' ? Number(value) : Number.NaN;
  if (!Number.isFinite(parsed)) {
    throw localError('invalid_response', `Backend returned an invalid ${label}`);
  }
  return parsed;
}

function parseScore(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  const parsed = parseFiniteDecimal(value, 'score');
  if (parsed < 0 || parsed > 100) {
    throw localError('invalid_response', 'Backend returned an invalid score');
  }
  return parsed;
}

function parseNonNegativeDecimal(value: string | number | null | undefined, label: string): number | null {
  if (value === null || value === undefined) return null;
  const parsed = parseFiniteDecimal(value, label);
  if (parsed < 0) {
    throw localError('invalid_response', `Backend returned an invalid ${label}`);
  }
  return parsed;
}

function validateScoreComponent(value: number | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  if (!Number.isInteger(value) || value < 0 || value > 100) {
    throw localError('invalid_response', 'Backend returned an invalid score component');
  }
  return value;
}

function boundedValues(values: unknown): values is unknown[] {
  if (!Array.isArray(values) || values.length > 100) return false;
  for (const item of values) {
    try {
      const encoded = JSON.stringify(item);
      if (encoded !== undefined && encoded.length > 16 * 1024) return false;
    } catch {
      return false;
    }
  }
  return true;
}

function normalizeOptionalNote(note: string | null | undefined): string | null {
  if (note === null || note === undefined) return null;
  const trimmed = note.trim();
  if ([...trimmed].length > 4000) {
    throw localError('invalid_input', 'Bookmark note is too long');
  }
  return trimmed.length === 0 ? null : trimmed;
}

function mapUser(raw: RawUser): User {
  if (
    !raw ||
    typeof raw.id !== 'string' ||
    typeof raw.email !== 'string' ||
    typeof raw.display_name !== 'string' ||
    typeof raw.is_active !== 'boolean'
  ) {
    throw localError('invalid_response', 'Backend returned an invalid user profile');
  }
  return {
    id: raw.id,
    email: raw.email,
    displayName: raw.display_name,
    isActive: raw.is_active,
  };
}

function mapRadar(raw: RawRadar): RadarRecord {
  if (
    !raw ||
    typeof raw.id !== 'string' ||
    typeof raw.name !== 'string' ||
    typeof raw.goal !== 'string' ||
    !RADAR_TYPES.has(raw.radar_type) ||
    !RESOURCE_STATUSES.has(raw.status) ||
    !Array.isArray(raw.categories) ||
    !Array.isArray(raw.keywords) ||
    typeof raw.notification_threshold !== 'number'
  ) {
    throw localError('invalid_response', 'Backend returned an invalid Radar');
  }
  return {
    id: raw.id,
    name: raw.name,
    description: raw.description ?? null,
    goal: raw.goal,
    radarType: raw.radar_type,
    categories: raw.categories,
    keywords: raw.keywords,
    status: raw.status,
    notificationThreshold: raw.notification_threshold,
  };
}

function mapSource(raw: RawSource): SourceRecord {
  canonicalUuid(raw?.id, 'Source identity');
  if (
    typeof raw.name !== 'string' ||
    !SOURCE_TYPES.has(raw.source_type) ||
    typeof raw.url !== 'string' ||
    typeof raw.normalized_url !== 'string' ||
    typeof raw.poll_interval_minutes !== 'number' ||
    !RESOURCE_STATUSES.has(raw.status)
  ) {
    throw localError('invalid_response', 'Backend returned an invalid Source');
  }
  const sourceFamily =
    raw.source_family && SOURCE_FAMILIES.has(raw.source_family) ? raw.source_family : undefined;
  return {
    id: raw.id,
    name: raw.name,
    sourceType: raw.source_type,
    url: raw.url,
    normalizedUrl: raw.normalized_url,
    pollIntervalMinutes: raw.poll_interval_minutes,
    status: raw.status,
    ...(sourceFamily ? { sourceFamily } : {}),
  };
}

function mapCollectionRun(raw: RawCollectionRun): CollectionRun {
  if (!raw || !COLLECTION_STATUSES.has(raw.status)) {
    throw localError('invalid_response', 'Backend returned an invalid CollectionRun');
  }
  return {
    id: raw.id,
    sourceId: raw.source_id,
    status: raw.status,
    startedAt: raw.started_at ?? null,
    finishedAt: raw.finished_at ?? null,
    createdAt: raw.created_at ?? null,
    updatedAt: raw.updated_at ?? null,
    fetchedCount: raw.fetched_count,
    createdCount: raw.created_count,
    duplicateCount: raw.duplicate_count,
    failedCount: raw.failed_count,
    ...(typeof raw.analyzed_count === 'number' && Number.isInteger(raw.analyzed_count) && raw.analyzed_count >= 0
      ? { analyzedCount: raw.analyzed_count }
      : {}),
    ...(typeof raw.scored_opportunity_count === 'number' &&
    Number.isInteger(raw.scored_opportunity_count) &&
    raw.scored_opportunity_count >= 0
      ? { scoredOpportunityCount: raw.scored_opportunity_count }
      : {}),
    errorCode: raw.error_code ?? null,
    errorMessage: raw.error_message ?? null,
  };
}

function mapIntelligence(raw: RawIntelligence): IntelligenceItem {
  canonicalUuid(raw?.id, 'Intelligence identity');
  canonicalUuid(raw?.document_id, 'Document identity');
  canonicalUuid(raw?.radar_id, 'Radar identity');
  if (!ANALYSIS_STATUSES.has(raw.status)) {
    throw localError('invalid_response', 'Backend returned an invalid analysis status');
  }
  if (raw.recommendation !== null && raw.recommendation !== undefined && !RECOMMENDATIONS.has(raw.recommendation)) {
    throw localError('invalid_response', 'Backend returned an invalid recommendation');
  }
  return {
    id: raw.id,
    documentId: raw.document_id,
    radarId: raw.radar_id,
    title: raw.title,
    canonicalUrl: raw.canonical_url,
    summary: raw.summary ?? null,
    category: raw.category ?? null,
    relevance: validateScoreComponent(raw.relevance),
    importance: validateScoreComponent(raw.importance),
    novelty: validateScoreComponent(raw.novelty),
    impact: validateScoreComponent(raw.impact),
    radarScore: parseScore(raw.radar_score),
    recommendation: raw.recommendation ?? null,
    reason: raw.reason ?? null,
    status: raw.status,
    errorCode: raw.error_code ?? null,
    errorMessage: raw.error_message ?? null,
    pipelineVersion: raw.pipeline_version,
    promptVersion: raw.prompt_version,
    provider: raw.provider ?? null,
    model: raw.model ?? null,
    bookmarked: Boolean(raw.bookmarked),
    createdAt: raw.created_at,
    updatedAt: raw.updated_at,
  };
}

function mapBookmark(raw: RawBookmark): Bookmark {
  canonicalUuid(raw?.id, 'Bookmark identity');
  canonicalUuid(raw?.document_id, 'Document identity');
  if (raw.analysis_id !== null && raw.analysis_id !== undefined) {
    canonicalUuid(raw.analysis_id, 'Analysis identity');
  }
  if (raw.radar_id !== null && raw.radar_id !== undefined) {
    canonicalUuid(raw.radar_id, 'Radar identity');
  }
  return {
    id: raw.id,
    documentId: raw.document_id,
    note: raw.note ?? null,
    title: raw.title,
    canonicalUrl: raw.canonical_url,
    analysisId: raw.analysis_id ?? null,
    radarId: raw.radar_id ?? null,
    summary: raw.summary ?? null,
    category: raw.category ?? null,
    radarScore: parseScore(raw.radar_score),
    recommendation: raw.recommendation ?? null,
    createdAt: raw.created_at,
    updatedAt: raw.updated_at,
  };
}

function mapMemoryItem(raw: RawMemorySearchItem): MemorySearchItem {
  canonicalUuid(raw?.analysis_id, 'Analysis identity');
  canonicalUuid(raw?.document_id, 'Document identity');
  canonicalUuid(raw?.radar_id, 'Radar identity');
  const similarity = parseNonNegativeDecimal(raw.similarity, 'memory similarity');
  if (similarity === null || similarity > 1) {
    throw localError('invalid_response', 'Backend returned an invalid memory similarity');
  }
  return {
    analysisId: raw.analysis_id,
    documentId: raw.document_id,
    radarId: raw.radar_id,
    title: raw.title,
    canonicalUrl: raw.canonical_url,
    summary: raw.summary ?? null,
    category: raw.category ?? null,
    radarScore: parseScore(raw.radar_score),
    recommendation: raw.recommendation ?? null,
    excerpt: raw.excerpt,
    similarity,
    occurredAt: raw.occurred_at,
    bookmarked: Boolean(raw.bookmarked),
  };
}

function mapOpportunityScore(raw: RawOpportunityScore, expectedRadar?: string): OpportunityScore {
  canonicalUuid(raw.id, 'Opportunity score identity');
  const radarId = canonicalUuid(raw.radar_id, 'Radar identity');
  if (expectedRadar && expectedRadar !== radarId) {
    throw localError('invalid_response', 'Backend returned an opportunity for a different Radar');
  }
  if (!OPPORTUNITY_RECOMMENDATIONS.has(raw.recommendation)) {
    throw localError('invalid_response', 'Backend returned an invalid opportunity recommendation');
  }
  if (!boundedValues(raw.disqualifiers)) {
    throw localError('invalid_response', 'Backend returned invalid opportunity disqualifiers');
  }
  return {
    id: raw.id,
    radarId,
    scoreVersion: raw.score_version,
    hardFilterPassed: Boolean(raw.hard_filter_passed),
    disqualifiers: raw.disqualifiers,
    fit: validateScoreComponent(raw.fit),
    expectedValue: validateScoreComponent(raw.expected_value),
    completionProbability: validateScoreComponent(raw.completion_probability),
    effortEfficiency: validateScoreComponent(raw.effort_efficiency),
    timeToDelivery: validateScoreComponent(raw.time_to_delivery),
    competition: validateScoreComponent(raw.competition),
    ambiguity: validateScoreComponent(raw.ambiguity),
    risk: validateScoreComponent(raw.risk),
    overallScore: parseScore(raw.overall_score),
    recommendation: raw.recommendation,
    reason: raw.reason,
    scoredAt: raw.scored_at,
  };
}

function mapOpportunity(raw: RawOpportunity, expectedRadar?: string): Opportunity {
  canonicalUuid(raw?.id, 'Opportunity identity');
  canonicalUuid(raw?.source_id, 'Source identity');
  if (!OPPORTUNITY_STATUSES.has(raw.status)) {
    throw localError('invalid_response', 'Backend returned an invalid opportunity status');
  }
  if (!boundedValues(raw.skills)) {
    throw localError('invalid_response', 'Backend returned invalid opportunity skills');
  }
  return {
    id: raw.id,
    sourceId: raw.source_id,
    title: raw.title,
    platform: raw.platform ?? null,
    description: raw.description,
    budgetMin: parseNonNegativeDecimal(raw.budget_min, 'opportunity minimum budget'),
    budgetMax: parseNonNegativeDecimal(raw.budget_max, 'opportunity maximum budget'),
    currency: raw.currency ?? null,
    skills: raw.skills,
    deadline: raw.deadline ?? null,
    publishedAt: raw.published_at ?? null,
    estimatedEffortHours: parseNonNegativeDecimal(raw.estimated_effort_hours, 'opportunity effort'),
    deliveryType: raw.delivery_type ?? null,
    profileVersion: raw.profile_version,
    sourceUrl: raw.source_url,
    status: raw.status,
    createdAt: raw.created_at,
    updatedAt: raw.updated_at,
    score: raw.score ? mapOpportunityScore(raw.score, expectedRadar) : null,
  };
}

function mapNotification(raw: RawNotification): NotificationItem {
  canonicalUuid(raw?.id, 'Notification identity');
  if (
    !NOTIFICATION_KINDS.has(raw.kind) ||
    !NOTIFICATION_STATUSES.has(raw.status) ||
    !NOTIFICATION_PRIORITIES.has(raw.priority)
  ) {
    throw localError('invalid_response', 'Backend returned an invalid notification');
  }
  const analysisId = raw.analysis_id ? canonicalUuid(raw.analysis_id, 'Analysis identity') : null;
  const opportunityId = raw.opportunity_id ? canonicalUuid(raw.opportunity_id, 'Opportunity identity') : null;
  const targetMatches =
    raw.kind === 'intelligence' ? analysisId !== null && opportunityId === null : analysisId === null && opportunityId !== null;
  if (!targetMatches) {
    throw localError('invalid_response', 'Notification target does not match its kind');
  }
  return {
    id: raw.id,
    kind: raw.kind,
    analysisId,
    opportunityId,
    title: raw.title,
    content: raw.content,
    priority: raw.priority,
    reason: raw.reason,
    url: raw.url ?? null,
    status: raw.status,
    createdAt: raw.created_at,
    readAt: raw.read_at ?? null,
  };
}

function validatePresetId(value: string): string {
  if (typeof value !== 'string' || !PRESET_ID_PATTERN.test(value)) {
    throw localError('invalid_input', 'Preset identity is outside the frozen contract');
  }
  return value;
}

function mapPresetSource(raw: RawPresetSource): PresetSourceItem {
  if (
    !raw ||
    typeof raw.id !== 'string' ||
    !PRESET_ID_PATTERN.test(raw.id) ||
    typeof raw.name_zh !== 'string' ||
    typeof raw.name_en !== 'string' ||
    typeof raw.url !== 'string' ||
    (raw.source_type !== 'rss' && raw.source_type !== 'url') ||
    !SOURCE_FAMILIES.has(raw.source_family) ||
    !PRESET_REGIONS.has(raw.region) ||
    !PRESET_LANGUAGES.has(raw.language) ||
    !Number.isInteger(raw.poll_interval_minutes) ||
    raw.poll_interval_minutes < 15 ||
    raw.poll_interval_minutes > 10080
  ) {
    throw localError('invalid_response', 'Backend returned an invalid preset source');
  }
  return {
    id: raw.id,
    nameZh: raw.name_zh,
    nameEn: raw.name_en,
    url: raw.url,
    sourceType: raw.source_type,
    sourceFamily: raw.source_family,
    region: raw.region,
    language: raw.language,
    pollIntervalMinutes: raw.poll_interval_minutes,
  };
}

function mapPresetItem(raw: RawPresetItem): PresetCatalogItem {
  if (
    !raw ||
    typeof raw.id !== 'string' ||
    !PRESET_ID_PATTERN.test(raw.id) ||
    typeof raw.name_zh !== 'string' ||
    typeof raw.name_en !== 'string' ||
    typeof raw.description_zh !== 'string' ||
    typeof raw.description_en !== 'string' ||
    !PRESET_REGIONS.has(raw.region) ||
    !PRESET_LANGUAGES.has(raw.language) ||
    !RADAR_TYPES.has(raw.radar_type) ||
    !Array.isArray(raw.categories) ||
    !Array.isArray(raw.keywords) ||
    !Array.isArray(raw.sources)
  ) {
    throw localError('invalid_response', 'Backend returned an invalid preset template');
  }
  return {
    id: raw.id,
    nameZh: raw.name_zh,
    nameEn: raw.name_en,
    descriptionZh: raw.description_zh,
    descriptionEn: raw.description_en,
    region: raw.region,
    language: raw.language,
    radarType: raw.radar_type,
    categories: raw.categories,
    keywords: raw.keywords,
    sources: raw.sources.map(mapPresetSource),
  };
}

function mapWebhookConfig(raw: RawWebhookConfig): WebhookConfig {
  if (
    !raw ||
    typeof raw.configured !== 'boolean' ||
    (raw.provider !== null && !WEBHOOK_PROVIDERS.has(raw.provider)) ||
    (raw.masked_target !== null && typeof raw.masked_target !== 'string') ||
    !PRESET_LANGUAGES.has(raw.language) ||
    typeof raw.enabled !== 'boolean' ||
    !Number.isInteger(raw.min_score) ||
    raw.min_score < 0 ||
    raw.min_score > 100 ||
    typeof raw.daily_digest_enabled !== 'boolean'
  ) {
    throw localError('invalid_response', 'Backend returned an invalid webhook configuration');
  }
  return {
    configured: raw.configured,
    provider: raw.provider,
    maskedTarget: raw.masked_target ?? null,
    language: raw.language,
    enabled: raw.enabled,
    minScore: raw.min_score,
    dailyDigestEnabled: raw.daily_digest_enabled,
    lastSentAt: raw.last_sent_at ?? null,
    lastErrorCode: raw.last_error_code ?? null,
  };
}

export function createWebApi(options?: WebApiOptions) {
  let generation = 0;
  let accessToken: string | null = null;
  let refreshToken: string | null = null;
  let currentUser: User | null = null;
  let refreshInFlight: { gen: number; promise: Promise<string> } | null = null;

  const envBase = configuredEnvBaseUrl();
  const rawBase = options?.baseUrl !== undefined ? options.baseUrl : envBase || DEFAULT_BASE_URL;
  const explicitBaseUrl = options?.explicitBaseUrl ?? Boolean(options?.baseUrl || envBase);
  const timeoutMs = options?.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const probeTimeoutMs = options?.probeTimeoutMs ?? PROBE_TIMEOUT_MS;

  const getStorage = (): Storage | null => {
    if (options && 'storage' in options) return options.storage ?? null;
    try {
      return typeof window !== 'undefined' ? window.sessionStorage : null;
    } catch {
      return null;
    }
  };

  const readStoredRefresh = (): string | null => {
    try {
      const stored = getStorage()?.getItem(WEB_REFRESH_STORAGE_KEY);
      return typeof stored === 'string' && stored.length > 0 ? stored : null;
    } catch {
      return null;
    }
  };

  const writeStoredRefresh = (token: string | null): void => {
    try {
      const store = getStorage();
      if (!store) return;
      if (token) store.setItem(WEB_REFRESH_STORAGE_KEY, token);
      else store.removeItem(WEB_REFRESH_STORAGE_KEY);
    } catch {
      // Browser storage may be disabled or private-mode restricted; keep in-memory session functional.
    }
  };

  const resolveEndpoint = () => normalizeBaseUrl(rawBase);

  const displayOrigin = (): string => {
    const resolved = resolveEndpoint();
    if (!resolved.isRelative) return resolved.baseUrl;
    if (typeof window !== 'undefined' && window.location?.origin && window.location.origin !== 'null') {
      return `${window.location.origin}${resolved.baseUrl}`;
    }
    return resolved.baseUrl;
  };

  const clearAndFence = () => {
    generation += 1;
    accessToken = null;
    refreshToken = null;
    currentUser = null;
    refreshInFlight = null;
    writeStoredRefresh(null);
  };

  const currentRefreshToken = (): string | null => refreshToken ?? readStoredRefresh();

  const hasStoredSession = (): boolean => Boolean(accessToken || currentRefreshToken());

  const invokeFetch = (input: string, init: RequestInit): Promise<Response> => {
    const fn = options?.fetchImpl ?? globalThis.fetch;
    if (typeof fn !== 'function') {
      return Promise.reject(localError('network', 'Fetch API is unavailable in this environment.'));
    }
    return fn(input, init);
  };

  const send = async (
    method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
    path: string,
    opts?: {
      body?: Record<string, unknown>;
      accessToken?: string;
      idempotencyKey?: string;
      timeout?: number;
    },
  ): Promise<HttpResult> => {
    const { baseUrl } = resolveEndpoint();
    const url = `${baseUrl}/${path.replace(/^\/+/, '')}`;
    const headers: Record<string, string> = { Accept: 'application/json' };
    if (opts?.accessToken) headers.Authorization = `Bearer ${opts.accessToken}`;
    if (opts?.idempotencyKey) headers['Idempotency-Key'] = opts.idempotencyKey;

    let encodedBody: string | undefined;
    if (opts?.body !== undefined) {
      encodedBody = JSON.stringify(opts.body);
      if (new TextEncoder().encode(encodedBody).byteLength > REQUEST_LIMIT) {
        throw localError('request_too_large', 'Request exceeds the client payload limit.');
      }
      headers['Content-Type'] = 'application/json';
    }

    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), opts?.timeout ?? timeoutMs) : null;
    try {
      const response = await invokeFetch(url, {
        method,
        headers,
        body: encodedBody,
        redirect: 'manual',
        signal: controller?.signal,
      });
      if (response.type === 'opaqueredirect' || (response.status >= 300 && response.status < 400)) {
        throw localError('redirect_denied', 'API redirects are not permitted', {
          status: response.status || undefined,
        });
      }
      const contentLength = response.headers?.get?.('content-length');
      if (contentLength && Number(contentLength) > RESPONSE_LIMIT) {
        throw localError('response_too_large', 'Response exceeds the client size limit', { status: response.status });
      }
      const bodyText = await response.text();
      if (new TextEncoder().encode(bodyText).byteLength > RESPONSE_LIMIT) {
        throw localError('response_too_large', 'Response exceeds the client size limit', { status: response.status });
      }
      return {
        status: response.status,
        ok: response.ok,
        bodyText,
        contentType: response.headers?.get?.('content-type') ?? '',
        location: response.headers?.get?.('location') ?? null,
      };
    } catch (error) {
      if (isBridgeError(error)) throw error;
      throw localError('network', 'Web API request failed.');
    } finally {
      if (timer !== null) clearTimeout(timer);
    }
  };

  const refreshSingleFlight = async (gen: number, failedAccess: string | null): Promise<string> => {
    if (generation !== gen) {
      throw localError('stale_session', 'Session changed while request was in flight');
    }
    if (failedAccess && accessToken && accessToken !== failedAccess) {
      return accessToken;
    }
    if (refreshInFlight && refreshInFlight.gen === gen) {
      return refreshInFlight.promise;
    }

    const execute = (async () => {
      const token = currentRefreshToken();
      if (!token) {
        throw localError('authentication_required', 'Sign in is required');
      }
      const response = await send('POST', 'auth/refresh', { body: { refresh_token: token } });
      if (!response.ok) {
        const err = remoteError(response);
        if (err.status === 401 && generation === gen) {
          clearAndFence();
        }
        throw err;
      }
      const refreshed = parseJson<RawRefreshResponse>(response);
      if (
        !refreshed?.tokens ||
        typeof refreshed.tokens.access_token !== 'string' ||
        typeof refreshed.tokens.refresh_token !== 'string'
      ) {
        throw localError('invalid_response', 'Backend returned an invalid refresh response', {
          status: response.status,
        });
      }
      if (generation !== gen) {
        throw localError('stale_session', 'Session changed while refresh was in flight');
      }
      accessToken = refreshed.tokens.access_token;
      refreshToken = refreshed.tokens.refresh_token;
      writeStoredRefresh(refreshToken);
      return accessToken;
    })();

    const entry = { gen, promise: execute };
    refreshInFlight = entry;
    try {
      return await execute;
    } finally {
      if (refreshInFlight === entry) refreshInFlight = null;
    }
  };

  const protectedRaw = async (
    method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
    path: string,
    opts?: { body?: Record<string, unknown>; idempotencyKey?: string },
  ): Promise<{ response: HttpResult; gen: number }> => {
    const gen = generation;
    let token = accessToken;
    if (!token) {
      if (currentRefreshToken()) {
        token = await refreshSingleFlight(gen, null);
      } else {
        throw localError('authentication_required', 'Sign in is required');
      }
    }
    const first = await send(method, path, {
      body: opts?.body,
      accessToken: token,
      idempotencyKey: opts?.idempotencyKey,
    });
    const response =
      first.status === 401
        ? await send(method, path, {
            body: opts?.body,
            accessToken: await refreshSingleFlight(gen, token),
            idempotencyKey: opts?.idempotencyKey,
          })
        : first;
    if (generation !== gen) {
      throw localError('stale_session', 'Session changed while request was in flight');
    }
    return { response, gen };
  };

  const protectedJson = async <T>(
    method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
    path: string,
    opts?: { body?: Record<string, unknown>; expectedStatus?: number },
  ): Promise<{ data: T; gen: number }> => {
    const { response, gen } = await protectedRaw(method, path, { body: opts?.body });
    if (opts?.expectedStatus !== undefined) {
      if (response.status !== opts.expectedStatus) {
        if (!response.ok) throw remoteError(response);
        throw localError('invalid_response', 'Backend returned an unexpected success status', {
          status: response.status,
        });
      }
    } else if (!response.ok) {
      throw remoteError(response);
    }
    const data = parseJson<T>(response);
    if (generation !== gen) {
      throw localError('stale_session', 'Session changed while request was in flight');
    }
    return { data, gen };
  };

  const protectedNoContent = async (method: 'POST' | 'DELETE', path: string): Promise<void> => {
    const { response, gen } = await protectedRaw(method, path);
    if (response.status !== 204 || response.bodyText.length > 0) {
      if (!response.ok) throw remoteError(response);
      throw localError('invalid_response', 'Backend returned an invalid no-content response', {
        status: response.status,
      });
    }
    if (generation !== gen) {
      throw localError('stale_session', 'Session changed while request was in flight');
    }
  };

  const authenticate = async (
    path: 'auth/login' | 'auth/register',
    email: string,
    password: string,
    displayName?: string,
  ): Promise<Session> => {
    if (!email.trim() || !password) {
      throw localError('invalid_input', 'Email and password are required');
    }
    clearAndFence();
    const gen = generation;
    const body =
      displayName !== undefined
        ? { email, password, display_name: displayName }
        : { email, password };
    const response = await send('POST', path, { body });
    if (!response.ok) throw remoteError(response);
    const auth = parseJson<RawAuthResponse>(response);
    if (
      !auth?.tokens ||
      typeof auth.tokens.access_token !== 'string' ||
      typeof auth.tokens.refresh_token !== 'string'
    ) {
      throw localError('invalid_response', 'Backend returned an invalid authentication response', {
        status: response.status,
      });
    }
    const user = mapUser(auth.user);
    if (generation !== gen) {
      throw localError('stale_session', 'Session changed while authentication was in flight');
    }
    accessToken = auth.tokens.access_token;
    refreshToken = auth.tokens.refresh_token;
    currentUser = user;
    writeStoredRefresh(refreshToken);
    return { authenticated: true, user };
  };

  const mapSourcePage = (raw: RawPage<RawSource>, expectedPage: number, expectedSize: number): SourcePage => {
    if (!raw || !Array.isArray(raw.items) || !pageOk(raw.page, raw.page_size, raw.total, raw.items.length, expectedPage, expectedSize)) {
      throw localError('invalid_response', 'Backend returned an invalid Source page');
    }
    return {
      items: raw.items.map(mapSource),
      page: raw.page,
      pageSize: raw.page_size,
      total: raw.total,
    };
  };

  const api = {
    async status(): Promise<BridgeStatus> {
      let origin: string;
      try {
        origin = displayOrigin();
      } catch (error) {
        return { available: false, error: isBridgeError(error) ? error : localError('origin_denied', 'API origin is invalid') };
      }
      try {
        const response = await send('GET', 'health/ready', { timeout: probeTimeoutMs });
        if (response.ok) {
          try {
            const parsed = JSON.parse(response.bodyText) as { status?: unknown };
            if (typeof parsed?.status === 'string') {
              return { available: true, origin };
            }
          } catch {
            // Non-JSON 200 (e.g., static SPA HTML fallback) means no API server is mounted.
          }
        } else if (parseEnvelope(response.bodyText)) {
          // Structured FlowTracer error (e.g., 503 service_not_ready) proves the Web API is reachable.
          return { available: true, origin };
        }
      } catch {
        // Network error or timeout when backend is not running.
      }
      if (explicitBaseUrl) {
        return { available: true, origin };
      }
      return { available: false };
    },

    async ready(): Promise<{ ready: boolean }> {
      const response = await send('GET', 'health/ready');
      if (!response.ok) throw remoteError(response);
      const data = parseJson<{ status?: unknown }>(response);
      if (typeof data?.status !== 'string') {
        throw localError('invalid_response', 'Backend returned an invalid readiness response', {
          status: response.status,
        });
      }
      return { ready: data.status === 'ready' };
    },

    login: (email: string, password: string) => authenticate('auth/login', email, password),

    register: (email: string, password: string, displayName: string) =>
      authenticate('auth/register', email, password, displayName),

    async refresh(): Promise<Session> {
      const gen = generation;
      await refreshSingleFlight(gen, accessToken);
      return { authenticated: accessToken !== null, user: currentUser ?? undefined };
    },

    async logout(): Promise<void> {
      const token = currentRefreshToken();
      clearAndFence();
      if (!token) return;
      const response = await send('POST', 'auth/logout', { body: { refresh_token: token } });
      if (!response.ok) throw remoteError(response);
    },

    async me(): Promise<User> {
      const { data, gen } = await protectedJson<RawUser>('GET', 'users/me');
      const user = mapUser(data);
      if (generation !== gen || accessToken === null) {
        throw localError('stale_session', 'Session changed while request was in flight');
      }
      currentUser = user;
      return user;
    },

    async radars(): Promise<RadarPage> {
      const { data } = await protectedJson<RawPage<RawRadar>>('GET', 'radars?page=1&page_size=100');
      if (!data || !Array.isArray(data.items)) {
        throw localError('invalid_response', 'Backend returned an invalid Radar page');
      }
      return {
        items: data.items.map(mapRadar),
        page: data.page,
        pageSize: data.page_size,
        total: data.total,
      };
    },

    async createRadar(input: RadarCreateInput): Promise<RadarRecord> {
      const name = input.name.trim();
      const goal = input.goal.trim();
      if ([...name].length < 1 || [...name].length > 120 || [...goal].length < 1 || [...goal].length > 4000) {
        throw localError('invalid_input', 'Radar name or goal is outside the allowed length');
      }
      const trimmedDesc = input.description?.trim() ?? '';
      const description = trimmedDesc.length > 0 ? trimmedDesc : null;
      const { data } = await protectedJson<RawRadar>('POST', 'radars', {
        body: { name, goal, radar_type: input.radarType, description },
      });
      return mapRadar(data);
    },

    async radar(radarId: string): Promise<RadarRecord> {
      const id = canonicalUuid(radarId, 'Radar identity');
      const { data } = await protectedJson<RawRadar>('GET', `radars/${id}`);
      if (data.id !== id) {
        throw localError('invalid_response', 'Backend returned a different Radar identity');
      }
      return mapRadar(data);
    },

    async updateRadar(radarId: string, input: RadarUpdateInput): Promise<RadarRecord> {
      const id = canonicalUuid(radarId, 'Radar identity');
      const name = input.name.trim();
      const goal = input.goal.trim();
      if (
        [...name].length < 1 ||
        [...name].length > 120 ||
        [...goal].length < 1 ||
        [...goal].length > 4000 ||
        !Number.isInteger(input.notificationThreshold) ||
        input.notificationThreshold < 0 ||
        input.notificationThreshold > 100
      ) {
        throw localError('invalid_input', 'Radar update is outside the allowed range');
      }
      const trimmedDesc = input.description?.trim() ?? '';
      const description = trimmedDesc.length > 0 ? trimmedDesc : null;
      const { data } = await protectedJson<RawRadar>('PATCH', `radars/${id}`, {
        body: {
          name,
          goal,
          radar_type: input.radarType,
          description,
          notification_threshold: input.notificationThreshold,
        },
      });
      if (data.id !== id) {
        throw localError('invalid_response', 'Backend returned a different Radar identity');
      }
      return mapRadar(data);
    },

    async pauseRadar(radarId: string): Promise<RadarRecord> {
      const id = canonicalUuid(radarId, 'Radar identity');
      const { data } = await protectedJson<RawRadar>('POST', `radars/${id}/pause`, { expectedStatus: 200 });
      if (data.id !== id || data.status !== 'paused') {
        throw localError('invalid_response', 'Backend returned a mismatched Radar lifecycle response');
      }
      return mapRadar(data);
    },

    async resumeRadar(radarId: string): Promise<RadarRecord> {
      const id = canonicalUuid(radarId, 'Radar identity');
      const { data } = await protectedJson<RawRadar>('POST', `radars/${id}/resume`, { expectedStatus: 200 });
      if (data.id !== id || data.status !== 'active') {
        throw localError('invalid_response', 'Backend returned a mismatched Radar lifecycle response');
      }
      return mapRadar(data);
    },

    async deleteRadar(radarId: string): Promise<void> {
      const id = canonicalUuid(radarId, 'Radar identity');
      await protectedNoContent('DELETE', `radars/${id}`);
    },

    async sources(page = 1, pageSize = 20): Promise<SourcePage> {
      const [pageNum, size] = validatePagination(page, pageSize);
      const { data } = await protectedJson<RawPage<RawSource>>('GET', `sources?page=${pageNum}&page_size=${size}`, {
        expectedStatus: 200,
      });
      return mapSourcePage(data, pageNum, size);
    },

    async radarSources(radarId: string, page = 1, pageSize = 20): Promise<SourcePage> {
      const id = canonicalUuid(radarId, 'Radar identity');
      const [pageNum, size] = validatePagination(page, pageSize);
      const { data } = await protectedJson<RawPage<RawSource>>(
        'GET',
        `radars/${id}/sources?page=${pageNum}&page_size=${size}`,
        { expectedStatus: 200 },
      );
      return mapSourcePage(data, pageNum, size);
    },

    async createSource(input: SourceCreateInput): Promise<SourceRecord> {
      const name = input.name.trim();
      const url = input.url.trim();
      if (
        [...name].length < 1 ||
        [...name].length > 160 ||
        url.length === 0 ||
        url.length > 2048 ||
        !Number.isInteger(input.pollIntervalMinutes) ||
        input.pollIntervalMinutes < 15 ||
        input.pollIntervalMinutes > 10080 ||
        (input.sourceType !== 'rss' && input.sourceType !== 'url')
      ) {
        throw localError('invalid_input', 'Source create input is outside the frozen contract');
      }
      let parsed: URL;
      try {
        parsed = new URL(url);
      } catch {
        throw localError('invalid_input', 'Source URL is invalid');
      }
      if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || parsed.username || parsed.password) {
        throw localError('invalid_input', 'Source URL must be HTTP(S) without embedded credentials');
      }
      if (input.sourceFamily !== undefined && !SOURCE_FAMILIES.has(input.sourceFamily)) {
        throw localError('invalid_input', 'Source family is outside the frozen contract');
      }
      const body: Record<string, unknown> = {
        name,
        source_type: input.sourceType,
        url,
        poll_interval_minutes: input.pollIntervalMinutes,
      };
      if (input.sourceFamily !== undefined) {
        body.source_family = input.sourceFamily;
      }
      const { data } = await protectedJson<RawSource>('POST', 'sources', { body, expectedStatus: 201 });
      return mapSource(data);
    },

    async bindSource(radarId: string, sourceId: string): Promise<void> {
      const radar = canonicalUuid(radarId, 'Radar identity');
      const source = canonicalUuid(sourceId, 'Source identity');
      await protectedNoContent('POST', `radars/${radar}/sources/${source}`);
    },

    async unbindSource(radarId: string, sourceId: string): Promise<void> {
      const radar = canonicalUuid(radarId, 'Radar identity');
      const source = canonicalUuid(sourceId, 'Source identity');
      await protectedNoContent('DELETE', `radars/${radar}/sources/${source}`);
    },

    async collectSource(sourceId: string, idempotencyKey: string): Promise<CollectionQueued> {
      const source = canonicalUuid(sourceId, 'Source identity');
      const key = canonicalUuid(idempotencyKey, 'Idempotency key');
      const { response, gen } = await protectedRaw('POST', `sources/${source}/collect`, { idempotencyKey: key });
      if (response.status !== 202) {
        if (!response.ok) throw remoteError(response);
        throw localError('invalid_response', 'Backend returned an unexpected collect status', {
          status: response.status,
        });
      }
      const queued = parseJson<RawCollectionQueued>(response);
      const runId = canonicalUuid(queued?.run_id, 'Collection run identity');
      if (!COLLECTION_STATUSES.has(queued.status)) {
        throw localError('invalid_response', 'Backend returned an invalid collection status');
      }
      if (response.location !== null) {
        const resolved = resolveEndpoint();
        const allowed = new Set([
          `/api/v1/collection-runs/${runId}`,
          `${resolved.basePath}/collection-runs/${runId}`,
          `${displayOrigin()}/collection-runs/${runId}`,
        ]);
        if (!allowed.has(response.location)) {
          throw localError('invalid_response', 'Collection Location is missing or unsafe');
        }
      }
      if (generation !== gen) {
        throw localError('stale_session', 'Session changed while request was in flight');
      }
      return { runId, status: queued.status };
    },

    async collectionRun(runId: string, sourceId: string): Promise<CollectionRun> {
      const run = canonicalUuid(runId, 'Collection run identity');
      const source = canonicalUuid(sourceId, 'Source identity');
      const { data } = await protectedJson<RawCollectionRun>('GET', `collection-runs/${run}`, { expectedStatus: 200 });
      if (data.id !== run || data.source_id !== source) {
        throw localError('invalid_response', 'Backend returned a mismatched CollectionRun identity');
      }
      return mapCollectionRun(data);
    },

    async sourceRuns(sourceId: string, page = 1, pageSize = 5): Promise<CollectionRunPage> {
      const source = canonicalUuid(sourceId, 'Source identity');
      const [pageNum, size] = validatePagination(page, pageSize);
      const { data } = await protectedJson<RawPage<RawCollectionRun>>(
        'GET',
        `sources/${source}/runs?page=${pageNum}&page_size=${size}`,
        { expectedStatus: 200 },
      );
      if (!data || !Array.isArray(data.items) || !pageOk(data.page, data.page_size, data.total, data.items.length, pageNum, size)) {
        throw localError('invalid_response', 'Backend returned an invalid CollectionRun page');
      }
      return {
        items: data.items.map(mapCollectionRun),
        page: data.page,
        pageSize: data.page_size,
        total: data.total,
      };
    },

    async retryCollectionRun(runId: string): Promise<CollectionQueued> {
      const run = canonicalUuid(runId, 'Collection run identity');
      const { response, gen } = await protectedRaw('POST', `collection-runs/${run}/retry`);
      if (response.status !== 202) {
        if (!response.ok) throw remoteError(response);
        throw localError('invalid_response', 'Backend returned an unexpected retry status', {
          status: response.status,
        });
      }
      const queued = parseJson<RawCollectionQueued>(response);
      const childRunId = canonicalUuid(queued?.run_id, 'Collection run identity');
      if (!COLLECTION_STATUSES.has(queued.status)) {
        throw localError('invalid_response', 'Backend returned an invalid collection status');
      }
      if (generation !== gen) {
        throw localError('stale_session', 'Session changed while request was in flight');
      }
      return { runId: childRunId, status: queued.status };
    },

    async intelligence(input: IntelligenceQuery): Promise<IntelligencePage> {
      const [page, size] = validatePagination(input.page, input.pageSize);
      const radar = input.radarId ? canonicalUuid(input.radarId, 'Radar identity') : null;
      const category = input.category !== undefined && input.category !== null ? input.category.trim() : null;
      if (
        (category !== null && (category.length === 0 || [...category].length > 120)) ||
        (input.minScore !== undefined &&
          input.minScore !== null &&
          (!Number.isFinite(input.minScore) || input.minScore < 0 || input.minScore > 100))
      ) {
        throw localError('invalid_input', 'Intelligence filters are outside the frozen contract');
      }
      const params = new URLSearchParams({ page: String(page), page_size: String(size) });
      if (radar) params.set('radar_id', radar);
      if (input.status) params.set('status', input.status);
      if (input.recommendation) params.set('recommendation', input.recommendation);
      if (category) params.set('category', category);
      if (input.minScore !== undefined && input.minScore !== null) params.set('min_score', String(input.minScore));

      const { data } = await protectedJson<RawPage<RawIntelligence>>('GET', `intelligence?${params.toString()}`, {
        expectedStatus: 200,
      });
      if (!data || !Array.isArray(data.items) || !pageOk(data.page, data.page_size, data.total, data.items.length, page, size)) {
        throw localError('invalid_response', 'Backend returned an invalid Intelligence page');
      }
      return {
        items: data.items.map(mapIntelligence),
        page: data.page,
        pageSize: data.page_size,
        total: data.total,
      };
    },

    async intelligenceDetail(analysisId: string, radarId: string): Promise<IntelligenceDetail> {
      const id = canonicalUuid(analysisId, 'Analysis identity');
      const radar = canonicalUuid(radarId, 'Radar identity');
      const { data } = await protectedJson<RawIntelligenceDetail>('GET', `intelligence/${id}`, { expectedStatus: 200 });
      if (data.id !== id || data.radar_id !== radar || !Number.isInteger(data.word_count) || data.word_count < 0) {
        throw localError('invalid_response', 'Backend returned a mismatched Intelligence detail');
      }
      return {
        ...mapIntelligence(data),
        content: data.content,
        author: data.author ?? null,
        language: data.language ?? null,
        wordCount: data.word_count,
      };
    },

    async bookmarks(page = 1, pageSize = 20): Promise<BookmarkPage> {
      const [pageNum, size] = validatePagination(page, pageSize);
      const { data } = await protectedJson<RawPage<RawBookmark>>('GET', `bookmarks?page=${pageNum}&page_size=${size}`, {
        expectedStatus: 200,
      });
      if (!data || !Array.isArray(data.items) || !pageOk(data.page, data.page_size, data.total, data.items.length, pageNum, size)) {
        throw localError('invalid_response', 'Backend returned an invalid bookmark page');
      }
      return {
        items: data.items.map(mapBookmark),
        page: pageNum,
        pageSize: size,
        total: data.total,
      };
    },

    async createBookmark(input: BookmarkCreateInput): Promise<Bookmark> {
      const documentId = canonicalUuid(input.documentId, 'Document identity');
      const note = normalizeOptionalNote(input.note);
      const { data } = await protectedJson<RawBookmark>('POST', 'bookmarks', {
        body: { document_id: documentId, note },
        expectedStatus: 201,
      });
      if (data.document_id !== documentId) {
        throw localError('invalid_response', 'Backend returned a mismatched bookmark');
      }
      return mapBookmark(data);
    },

    async updateBookmark(bookmarkId: string, note: string | null): Promise<Bookmark> {
      const id = canonicalUuid(bookmarkId, 'Bookmark identity');
      const normalized = normalizeOptionalNote(note);
      const { data } = await protectedJson<RawBookmark>('PATCH', `bookmarks/${id}`, {
        body: { note: normalized },
        expectedStatus: 200,
      });
      if (data.id !== id) {
        throw localError('invalid_response', 'Backend returned a mismatched bookmark');
      }
      return mapBookmark(data);
    },

    async deleteBookmark(bookmarkId: string): Promise<void> {
      const id = canonicalUuid(bookmarkId, 'Bookmark identity');
      await protectedNoContent('DELETE', `bookmarks/${id}`);
    },

    async searchMemory(input: MemorySearchInput): Promise<MemorySearchResult> {
      const query = input.query.trim();
      if (
        [...query].length < 1 ||
        [...query].length > 4000 ||
        !Number.isInteger(input.topK) ||
        input.topK < 1 ||
        input.topK > 50
      ) {
        throw localError('invalid_input', 'Memory search is outside the frozen contract');
      }
      const radarId = input.radarId ? canonicalUuid(input.radarId, 'Radar identity') : null;
      if (input.dateFrom && !validDatetime(input.dateFrom)) {
        throw localError('invalid_input', 'Memory search dates require a UTC offset');
      }
      if (input.dateTo && !validDatetime(input.dateTo)) {
        throw localError('invalid_input', 'Memory search dates require a UTC offset');
      }
      const { data } = await protectedJson<RawMemorySearchResponse>('POST', 'memory/search', {
        body: {
          query,
          top_k: input.topK,
          radar_id: radarId,
          date_from: input.dateFrom ?? null,
          date_to: input.dateTo ?? null,
          bookmarked_only: Boolean(input.bookmarkedOnly),
        },
        expectedStatus: 200,
      });
      if (!data || !Array.isArray(data.items) || data.query !== query || data.top_k !== input.topK || data.items.length > input.topK) {
        throw localError('invalid_response', 'Backend returned a mismatched memory search');
      }
      return {
        items: data.items.map(mapMemoryItem),
        query: data.query,
        topK: data.top_k,
      };
    },

    async opportunities(input: OpportunityQuery): Promise<OpportunityPage> {
      const [page, size] = validatePagination(input.page, input.pageSize);
      const radarId = input.radarId ? canonicalUuid(input.radarId, 'Radar identity') : null;
      if (
        input.minScore !== undefined &&
        input.minScore !== null &&
        (!Number.isFinite(input.minScore) || input.minScore < 0 || input.minScore > 100)
      ) {
        throw localError('invalid_input', 'Opportunity score is outside the frozen contract');
      }
      const currency = input.currency ? input.currency.trim() : null;
      if (currency && !CURRENCY_CODE.test(currency)) {
        throw localError('invalid_input', 'Opportunity filters are outside the frozen contract');
      }
      if (input.deadline && !validDatetime(input.deadline)) {
        throw localError('invalid_input', 'Opportunity filters are outside the frozen contract');
      }
      if (input.deadlineAfter && !validDatetime(input.deadlineAfter)) {
        throw localError('invalid_input', 'Opportunity filters are outside the frozen contract');
      }
      if (input.deadlineAfter && input.deadline && Date.parse(input.deadlineAfter) > Date.parse(input.deadline)) {
        throw localError('invalid_input', 'Opportunity deadline window start must not be after deadline');
      }
      if (input.scoreState && !OPPORTUNITY_SCORE_STATES.has(input.scoreState)) {
        throw localError('invalid_input', 'Opportunity score state is outside the frozen contract');
      }
      const params = new URLSearchParams({ page: String(page), page_size: String(size) });
      if (radarId) params.set('radar_id', radarId);
      if (input.status) params.set('status', input.status);
      if (input.recommendation) params.set('recommendation', input.recommendation);
      if (input.minScore !== undefined && input.minScore !== null) params.set('min_score', String(input.minScore));
      if (currency) params.set('currency', currency);
      if (input.deadline) params.set('deadline', input.deadline);
      if (input.deadlineAfter) params.set('deadline_after', input.deadlineAfter);
      if (input.scoreState) params.set('score_state', input.scoreState);

      const { data } = await protectedJson<RawOpportunityPage>('GET', `opportunities?${params.toString()}`, {
        expectedStatus: 200,
      });
      if (!data || !Array.isArray(data.items) || !pageOk(data.page, data.page_size, data.total, data.items.length, page, size)) {
        throw localError('invalid_response', 'Backend returned an invalid opportunity page');
      }
      const scoringProvider =
        data.scoring_provider && SCORING_PROVIDERS.has(data.scoring_provider) ? data.scoring_provider : undefined;
      return {
        items: data.items.map(item => mapOpportunity(item, radarId ?? undefined)),
        page,
        pageSize: size,
        total: data.total,
        ...(typeof data.scored_count === 'number' && Number.isInteger(data.scored_count) && data.scored_count >= 0
          ? { scoredCount: data.scored_count }
          : {}),
        ...(typeof data.unscored_count === 'number' && Number.isInteger(data.unscored_count) && data.unscored_count >= 0
          ? { unscoredCount: data.unscored_count }
          : {}),
        ...(scoringProvider ? { scoringProvider } : {}),
      };
    },

    async opportunity(opportunityId: string): Promise<Opportunity> {
      const id = canonicalUuid(opportunityId, 'Opportunity identity');
      const { data } = await protectedJson<RawOpportunity>('GET', `opportunities/${id}`, { expectedStatus: 200 });
      if (data.id !== id) {
        throw localError('invalid_response', 'Backend returned a mismatched opportunity');
      }
      return mapOpportunity(data);
    },

    async actionPayload(opportunityId: string): Promise<ActionPayload> {
      const id = canonicalUuid(opportunityId, 'Opportunity identity');
      const { data } = await protectedJson<RawActionPayload>('GET', `opportunities/${id}/action-payload`, {
        expectedStatus: 200,
      });
      if (
        data.opportunity_id !== id ||
        !data.payload ||
        typeof data.payload !== 'object' ||
        data.payload.requires_human_approval !== true
      ) {
        throw localError('invalid_response', 'Action payload identity or human approval requirement is invalid');
      }
      return {
        opportunityId: data.opportunity_id,
        payloadVersion: data.payload_version,
        payload: data.payload,
        payloadHash: data.payload_hash,
        generatedAt: data.generated_at,
      };
    },

    async notifications(input: NotificationQuery): Promise<NotificationPage> {
      const [page, size] = validatePagination(input.page, input.pageSize);
      const params = new URLSearchParams({ page: String(page), page_size: String(size) });
      if (input.status) params.set('status', input.status);
      if (input.priority) params.set('priority', input.priority);

      const { data } = await protectedJson<RawPage<RawNotification>>('GET', `notifications?${params.toString()}`, {
        expectedStatus: 200,
      });
      if (!data || !Array.isArray(data.items) || !pageOk(data.page, data.page_size, data.total, data.items.length, page, size)) {
        throw localError('invalid_response', 'Backend returned an invalid notification page');
      }
      return {
        items: data.items.map(mapNotification),
        page,
        pageSize: size,
        total: data.total,
      };
    },

    async readNotification(notificationId: string): Promise<NotificationItem> {
      const id = canonicalUuid(notificationId, 'Notification identity');
      const { data } = await protectedJson<RawNotification>('POST', `notifications/${id}/read`, {
        expectedStatus: 200,
      });
      if (data.id !== id || data.status !== 'read') {
        throw localError('invalid_response', 'Backend returned a mismatched notification read');
      }
      return mapNotification(data);
    },

    async readAllNotifications(): Promise<NotificationReadAll> {
      const { data } = await protectedJson<RawNotificationReadAll>('POST', 'notifications/read-all', {
        expectedStatus: 200,
      });
      if (!Number.isInteger(data.updated_count) || data.updated_count < 0 || !validDatetime(data.read_at)) {
        throw localError('invalid_response', 'Backend returned an invalid read-all response');
      }
      return {
        updatedCount: data.updated_count,
        readAt: data.read_at,
      };
    },

    async presets(query?: PresetQuery): Promise<PresetCatalog> {
      const params = new URLSearchParams();
      if (query?.region) {
        if (!PRESET_REGIONS.has(query.region)) {
          throw localError('invalid_input', 'Preset region filter is outside the frozen contract');
        }
        params.set('region', query.region);
      }
      if (query?.language) {
        if (!PRESET_LANGUAGES.has(query.language)) {
          throw localError('invalid_input', 'Preset language filter is outside the frozen contract');
        }
        params.set('language', query.language);
      }
      const suffix = params.toString();
      const { data } = await protectedJson<RawPresetCatalog>('GET', suffix ? `presets?${suffix}` : 'presets', {
        expectedStatus: 200,
      });
      if (!data || !Array.isArray(data.items) || !Number.isInteger(data.total) || data.total < 0 || data.items.length > data.total) {
        throw localError('invalid_response', 'Backend returned an invalid preset catalog');
      }
      return {
        items: data.items.map(mapPresetItem),
        total: data.total,
      };
    },

    async applyPreset(presetId: string, language: PresetLanguage = 'bilingual'): Promise<PresetApplyResult> {
      const id = validatePresetId(presetId);
      if (!PRESET_LANGUAGES.has(language)) {
        throw localError('invalid_input', 'Preset language is outside the frozen contract');
      }
      const { data } = await protectedJson<RawPresetApplyResult>('POST', `presets/${id}/apply`, {
        body: { language },
        expectedStatus: 201,
      });
      if (
        !data ||
        data.preset_id !== id ||
        typeof data.radar_name !== 'string' ||
        !Number.isInteger(data.sources_created) ||
        data.sources_created < 0 ||
        !Number.isInteger(data.sources_reused) ||
        data.sources_reused < 0 ||
        !Number.isInteger(data.sources_bound) ||
        data.sources_bound < 0
      ) {
        throw localError('invalid_response', 'Backend returned an invalid preset apply result');
      }
      const radarId = canonicalUuid(data.radar_id, 'Radar identity');
      return {
        presetId: data.preset_id,
        radarId,
        radarName: data.radar_name,
        sourcesCreated: data.sources_created,
        sourcesReused: data.sources_reused,
        sourcesBound: data.sources_bound,
      };
    },

    async webhookConfig(): Promise<WebhookConfig> {
      const { data } = await protectedJson<RawWebhookConfig>('GET', 'webhooks/config', { expectedStatus: 200 });
      return mapWebhookConfig(data);
    },

    async saveWebhookConfig(input: WebhookConfigInput): Promise<WebhookConfig> {
      if (
        !WEBHOOK_PROVIDERS.has(input.provider) ||
        !PRESET_LANGUAGES.has(input.language) ||
        typeof input.enabled !== 'boolean' ||
        typeof input.dailyDigestEnabled !== 'boolean' ||
        !Number.isInteger(input.minScore) ||
        input.minScore < 0 ||
        input.minScore > 100
      ) {
        throw localError('invalid_input', 'Webhook configuration is outside the frozen contract');
      }
      const body: Record<string, unknown> = {
        provider: input.provider,
        language: input.language,
        enabled: input.enabled,
        min_score: input.minScore,
        daily_digest_enabled: input.dailyDigestEnabled,
      };
      if (input.webhookUrl !== undefined && input.webhookUrl !== null) {
        const trimmedUrl = input.webhookUrl.trim();
        if (trimmedUrl.length > 0) {
          if (trimmedUrl.length > 2048) {
            throw localError('invalid_input', 'Webhook URL exceeds maximum length');
          }
          let parsed: URL;
          try {
            parsed = new URL(trimmedUrl);
          } catch {
            throw localError('invalid_input', 'Webhook URL is invalid');
          }
          if (parsed.protocol !== 'https:' || parsed.username || parsed.password || !parsed.hostname) {
            throw localError('invalid_input', 'Webhook URL must use HTTPS without embedded credentials');
          }
          body.webhook_url = trimmedUrl;
        }
      }
      const { data } = await protectedJson<RawWebhookConfig>('PUT', 'webhooks/config', {
        body,
        expectedStatus: 200,
      });
      return mapWebhookConfig(data);
    },

    async deleteWebhookConfig(): Promise<void> {
      await protectedNoContent('DELETE', 'webhooks/config');
    },

    async testWebhook(): Promise<WebhookTestResult> {
      const { data } = await protectedJson<RawWebhookTestResult>('POST', 'webhooks/test', { expectedStatus: 200 });
      if (
        !data ||
        typeof data.delivered !== 'boolean' ||
        !WEBHOOK_PROVIDERS.has(data.provider) ||
        (data.status_code !== null && !Number.isInteger(data.status_code)) ||
        (data.error_code !== null && typeof data.error_code !== 'string')
      ) {
        throw localError('invalid_response', 'Backend returned an invalid webhook test response');
      }
      return {
        delivered: data.delivered,
        provider: data.provider,
        statusCode: data.status_code ?? null,
        errorCode: data.error_code ?? null,
      };
    },

    hasStoredSession,
    clearSession: clearAndFence,
  };

  return api;
}

export const webApi = createWebApi();

export const hasStoredWebSession = () => webApi.hasStoredSession();
