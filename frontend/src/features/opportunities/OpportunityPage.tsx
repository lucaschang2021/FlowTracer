import { useEffect, useRef, useState } from 'react';
import { desktopApi, errorMessage } from '../../api/desktop';
import type {
  AccountRequest,
  ActionPayload,
  Opportunity,
  OpportunityPage as Page,
  OpportunityRecommendation,
  OpportunityStatus,
} from '../../api/product';
import type { UniverseRadar } from '../universe/model';
import { usePreferences } from '../../app/Preferences';
import '../memory/product.css';

type Props = { owner: string; radars: UniverseRadar[]; request: AccountRequest };
type Filters = {
  radarId: string;
  status: '' | OpportunityStatus;
  recommendation: '' | OpportunityRecommendation;
  minScore: string;
  currency: string;
  deadline: string;
  deadlineAfter: string;
};
type Translate = (zh: string, en: string) => string;
type UrgencyTone = 'expired' | 'urgent' | 'soon' | 'normal';
type DeadlineBadge = { tone: UrgencyTone; label: string; dateText: string };

const DAY_MS = 86_400_000;
const HOUR_MS = 3_600_000;
const empty: Filters = { radarId: '', status: '', recommendation: '', minScore: '', currency: '', deadline: '', deadlineAfter: '' };

const message = (value: unknown) => {
  const e = errorMessage(value);
  return e.requestId ? `${e.message} · request ${e.requestId}` : e.message;
};

const safe = (value: unknown) => {
  try {
    return typeof value === 'string' ? value : JSON.stringify(value);
  } catch {
    return '[unavailable]';
  }
};

function isSafeHttpUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && !parsed.username && !parsed.password;
  } catch {
    return false;
  }
}

function formatNumber(value: number): string {
  return value.toLocaleString('en-US', { maximumFractionDigits: 2 });
}

function formatBudget(min: number | null, max: number | null, currency: string | null, t: Translate): string {
  const prefix = currency ? `${currency} ` : '';
  if (min !== null && max !== null) {
    return min === max ? `${prefix}${formatNumber(min)}` : `${prefix}${formatNumber(min)} – ${formatNumber(max)}`;
  }
  if (min !== null) return `${t('最低', 'Min')} ${prefix}${formatNumber(min)}`;
  if (max !== null) return `${t('最高', 'Max')} ${prefix}${formatNumber(max)}`;
  return currency ? `${currency} · ${t('预算待定', 'Budget TBD')}` : '—';
}

function getDeadlineBadge(deadline: string | null, status: OpportunityStatus, t: Translate): DeadlineBadge | null {
  if (!deadline) return null;
  const targetMs = Date.parse(deadline);
  if (!Number.isFinite(targetMs)) return null;
  const dateText = deadline.slice(0, 10);
  const diff = targetMs - Date.now();
  if (status === 'expired' || diff <= 0) {
    return { tone: 'expired', label: t('已截止', 'Expired'), dateText };
  }
  if (diff < DAY_MS) {
    const hours = Math.max(1, Math.ceil(diff / HOUR_MS));
    return { tone: 'urgent', label: t(`剩余 ${hours} 小时 · 紧急`, `${hours}h left · Urgent`), dateText };
  }
  const days = Math.ceil(diff / DAY_MS);
  if (days <= 3) {
    return { tone: 'urgent', label: t(`剩余 ${days} 天 · 紧急`, `${days}d left · Urgent`), dateText };
  }
  if (days <= 14) {
    return { tone: 'soon', label: t(`剩余 ${days} 天`, `${days}d left`), dateText };
  }
  return { tone: 'normal', label: t(`剩余 ${days} 天`, `${days}d left`), dateText };
}

function toDatetimeLocalValue(daysFromNow: number, baseNow: Date = new Date()): string {
  const target = new Date(baseNow.getTime() + daysFromNow * DAY_MS);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${target.getFullYear()}-${pad(target.getMonth() + 1)}-${pad(target.getDate())}T${pad(target.getHours())}:${pad(target.getMinutes())}`;
}

function recommendationLabel(rec: OpportunityRecommendation | null | undefined, t: Translate): string {
  switch (rec) {
    case 'act_now':
      return t('立即行动 (act_now)', 'Act now (act_now)');
    case 'review':
      return t('人工复核 (review)', 'Review (review)');
    case 'watch':
      return t('持续观察 (watch)', 'Watch (watch)');
    case 'dismiss':
      return t('忽略 (dismiss)', 'Dismiss (dismiss)');
    default:
      return t('未评分', 'unscored');
  }
}

function buildActionSummary(detail: Opportunity, payload: ActionPayload | null, t: Translate): string {
  const badge = getDeadlineBadge(detail.deadline, detail.status, t);
  const budget = formatBudget(detail.budgetMin, detail.budgetMax, detail.currency, t);
  const lines = [
    `${t('机会标题', 'Opportunity')}: ${detail.title}`,
    `${t('发布平台', 'Portal / Platform')}: ${detail.platform ?? '—'}`,
    `${t('状态', 'Status')}: ${detail.status}`,
    `${t('推荐动作', 'Recommendation')}: ${recommendationLabel(detail.score?.recommendation, t)}`,
    `${t('综合评分', 'Score')}: ${detail.score?.overallScore ?? '—'}`,
    `${t('预算', 'Budget')}: ${budget}`,
    `${t('截止日期', 'Deadline')}: ${detail.deadline ?? '—'}${badge ? ` (${badge.label})` : ''}`,
    `${t('来源链接', 'Source URL')}: ${detail.sourceUrl}`,
  ];
  if (detail.score) {
    lines.push(
      `${t('硬性过滤', 'Hard filter')}: ${detail.score.hardFilterPassed ? t('通过', 'passed') : t('未通过', 'failed')}`,
    );
    if (detail.score.reason) lines.push(`${t('评估理由', 'Reason')}: ${detail.score.reason}`);
  }
  if (detail.skills.length > 0) {
    lines.push(`${t('关键标签 / 技能', 'Tags / Skills')}: ${detail.skills.map(safe).join(', ')}`);
  }
  if (payload) {
    lines.push(`${t('行动载荷版本', 'Payload version')}: ${payload.payloadVersion} (${payload.payloadHash})`);
    const checklist = payload.payload.checklist ?? payload.payload.steps ?? payload.payload.next_steps;
    if (Array.isArray(checklist) && checklist.length > 0) {
      lines.push(`${t('复核清单', 'Review checklist')}:`);
      for (const item of checklist) lines.push(`- ${safe(item)}`);
    }
  }
  lines.push(
    t(
      '注：所有申报、投标或提交动作均须人工复核批准，FlowTracer 仅提供只读情报。',
      'Note: Human approval is required for any bid, grant, or policy submission; FlowTracer is read-only.',
    ),
  );
  return lines.join('\n');
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to legacy textarea copy fallback.
  }
  try {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

export function OpportunityPage({ owner, radars, request }: Props) {
  const { t } = usePreferences();
  const [draft, setDraft] = useState(empty);
  const [filters, setFilters] = useState(empty);
  const [deadlinePreset, setDeadlinePreset] = useState<7 | 30 | null>(null);
  const [page, setPage] = useState(1);
  const [data, setData] = useState<Page | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [detail, setDetail] = useState<Opportunity | null>(null);
  const [payload, setPayload] = useState<ActionPayload | null>(null);
  const [detailError, setDetailError] = useState('');
  const [detailLoading, setDetailLoading] = useState(false);
  const [copyNote, setCopyNote] = useState('');
  const gen = useRef(0);
  const detailGen = useRef(0);
  const pendingDetail = useRef<string | null>(null);
  const triggers = useRef(new Map<string, HTMLButtonElement>());
  const copyTimer = useRef<number | null>(null);

  useEffect(() => {
    const id = ++gen.current;
    setLoading(true);
    setError('');
    const min = filters.minScore === '' ? null : Number(filters.minScore);
    const deadline = filters.deadline ? new Date(filters.deadline).toISOString() : null;
    const deadlineAfter = filters.deadlineAfter || null;
    void request(() =>
      desktopApi.opportunities({
        page,
        pageSize: 10,
        radarId: filters.radarId || null,
        status: filters.status || null,
        recommendation: filters.recommendation || null,
        minScore: min,
        currency: filters.currency || null,
        deadline,
        ...(deadlineAfter ? { deadlineAfter } : {}),
      }),
    )
      .then(value => {
        if (id === gen.current) setData(value);
      })
      .catch(value => {
        if (id === gen.current) setError(message(value));
      })
      .finally(() => {
        if (id === gen.current) setLoading(false);
      });
    return () => {
      gen.current += 1;
    };
  }, [owner, filters, page, retry, request]);

  useEffect(
    () => () => {
      detailGen.current += 1;
      pendingDetail.current = null;
      if (copyTimer.current !== null) clearTimeout(copyTimer.current);
    },
    [owner, request],
  );

  const showCopyNote = (text: string) => {
    setCopyNote(text);
    if (copyTimer.current !== null) clearTimeout(copyTimer.current);
    copyTimer.current = window.setTimeout(() => {
      setCopyNote('');
      copyTimer.current = null;
    }, 3000);
  };

  const applyQuickFilter = (next: Filters, nextDeadlinePreset: 7 | 30 | null) => {
    setError('');
    setDeadlinePreset(nextDeadlinePreset);
    setDraft(next);
    setFilters(next);
    setPage(1);
  };

  const toggleRecommendationPill = (rec: OpportunityRecommendation) => {
    const nextRec = filters.recommendation === rec ? '' : rec;
    applyQuickFilter({ ...filters, recommendation: nextRec }, deadlinePreset);
  };

  const toggleDeadlinePill = (days: 7 | 30) => {
    if (deadlinePreset === days) {
      applyQuickFilter({ ...filters, deadline: '', deadlineAfter: '' }, null);
    } else {
      const now = new Date();
      applyQuickFilter(
        {
          ...filters,
          status: 'active',
          deadline: toDatetimeLocalValue(days, now),
          deadlineAfter: now.toISOString(),
        },
        days,
      );
    }
  };

  const toggleActiveOnly = () => {
    const nextStatus = filters.status === 'active' ? '' : 'active';
    applyQuickFilter(
      {
        ...filters,
        status: nextStatus,
        ...(nextStatus === '' && deadlinePreset !== null ? { deadline: '', deadlineAfter: '' } : {}),
      },
      nextStatus === '' ? null : deadlinePreset,
    );
  };

  const apply = (event: React.FormEvent) => {
    event.preventDefault();
    const min = draft.minScore === '' ? null : Number(draft.minScore);
    if (min !== null && (!Number.isFinite(min) || min < 0 || min > 100)) {
      setError(t('最低分必须是 0–100 的有限数字。', 'Minimum score must be a finite number from 0–100.'));
      return;
    }
    if (draft.currency && !/^[A-Z]{3}$/.test(draft.currency)) {
      setError(t('货币必须是三个大写字母。', 'Currency must be three uppercase letters.'));
      return;
    }
    if (draft.deadline && !Number.isFinite(new Date(draft.deadline).getTime())) {
      setError(t('截止日期无效。', 'Deadline is invalid.'));
      return;
    }
    const nextFilters = draft.deadline ? draft : { ...draft, deadlineAfter: '' };
    setPage(1);
    setFilters(nextFilters);
  };

  const open = async (id: string) => {
    const generation = ++detailGen.current;
    pendingDetail.current = id;
    setDetailLoading(true);
    setDetailError('');
    setDetail(null);
    setPayload(null);
    setCopyNote('');
    try {
      const value = await request(() => desktopApi.opportunity(id));
      if (generation !== detailGen.current) return;
      setDetail(value);
      try {
        const action = await request(() => desktopApi.actionPayload(id));
        if (generation === detailGen.current) setPayload(action);
      } catch (value) {
        if (generation === detailGen.current) setDetailError(message(value));
      }
    } catch (value) {
      if (generation === detailGen.current) setDetailError(message(value));
    } finally {
      if (generation === detailGen.current) setDetailLoading(false);
    }
  };

  const back = () => {
    const id = pendingDetail.current ?? detail?.id;
    detailGen.current += 1;
    pendingDetail.current = null;
    setDetail(null);
    setPayload(null);
    setDetailError('');
    setDetailLoading(false);
    setCopyNote('');
    requestAnimationFrame(() => id && triggers.current.get(id)?.focus());
  };

  const copySourceUrl = async () => {
    if (!detail) return;
    const ok = await copyText(detail.sourceUrl);
    showCopyNote(
      ok
        ? t('已复制来源链接。', 'Source URL copied.')
        : t('无法访问剪贴板，请手动复制下方链接。', 'Clipboard unavailable; copy the URL below manually.'),
    );
  };

  const copyActionSummary = async () => {
    if (!detail) return;
    const ok = await copyText(buildActionSummary(detail, payload, t));
    showCopyNote(
      ok
        ? t('已复制行动摘要与复核清单。', 'Action summary & review checklist copied.')
        : t('无法访问剪贴板，请手动复制详情。', 'Clipboard unavailable; copy details manually.'),
    );
  };

  if (detail || detailLoading || (detailError && payload === null)) {
    const detailBadge = detail ? getDeadlineBadge(detail.deadline, detail.status, t) : null;
    const budgetText = detail ? formatBudget(detail.budgetMin, detail.budgetMax, detail.currency, t) : '—';
    return (
      <section className="product-page" aria-labelledby="opp-detail">
        <span className="eyebrow">FLOWTRACER / OPPORTUNITIES</span>
        <h1 id="opp-detail">{t('机会详情', 'Opportunity detail')}</h1>
        <button className="text-button" onClick={back}>
          {t('← 返回机会列表', '← Back to opportunities')}
        </button>
        {detailLoading ? (
          <p role="status">{t('正在载入机会…', 'Loading opportunity…')}</p>
        ) : !detail ? (
          <div className="product-state" role="alert">
            <p>{detailError}</p>
            <button className="text-button" onClick={back}>
              {t('返回列表', 'Back')}
            </button>
          </div>
        ) : (
          <article className="product-detail">
            <header className="opp-detail-head">
              <h2>{detail.title}</h2>
              <div className="opp-badge-row">
                {detail.score?.recommendation && (
                  <span className={`opp-badge opp-badge-${detail.score.recommendation}`}>
                    {recommendationLabel(detail.score.recommendation, t)}
                  </span>
                )}
                {detailBadge && (
                  <span className={`opp-badge opp-badge-${detailBadge.tone}`}>{detailBadge.label}</span>
                )}
              </div>
            </header>
            <p>{detail.description}</p>
            <div className="opp-action-bar">
              <button type="button" className="text-button" onClick={() => void copySourceUrl()}>
                {t('复制来源链接', 'Copy source URL')}
              </button>
              <button type="button" className="text-button" onClick={() => void copyActionSummary()}>
                {t('复制行动摘要', 'Copy action summary')}
              </button>
              {isSafeHttpUrl(detail.sourceUrl) && (
                <a className="text-button opp-source-link" href={detail.sourceUrl} target="_blank" rel="noopener noreferrer">
                  {t('打开官方来源', 'Open source link')}
                </a>
              )}
              {copyNote && (
                <span className="opp-copy-status" role="status" aria-live="polite">
                  {copyNote}
                </span>
              )}
            </div>
            <p className="opp-url-row">
              <small>{t('来源地址', 'Source URL')}:</small>{' '}
              <code className="opp-url-code">{detail.sourceUrl}</code>
            </p>
            <dl className="signal-facts">
              <div>
                <dt>{t('状态', 'Status')}</dt>
                <dd>{detail.status}</dd>
              </div>
              <div>
                <dt>{t('平台 / 机构', 'Portal / Agency')}</dt>
                <dd>{detail.platform ?? '—'}</dd>
              </div>
              <div>
                <dt>{t('预算', 'Budget')}</dt>
                <dd>{budgetText}</dd>
              </div>
              <div>
                <dt>{t('截止', 'Deadline')}</dt>
                <dd>
                  {detail.deadline ?? '—'}
                  {detailBadge ? ` · ${detailBadge.label}` : ''}
                </dd>
              </div>
              <div>
                <dt>{t('工时', 'Effort')}</dt>
                <dd>{detail.estimatedEffortHours ?? '—'}</dd>
              </div>
              <div>
                <dt>{t('最新分数', 'Latest score')}</dt>
                <dd>{detail.score?.overallScore ?? '—'}</dd>
              </div>
              <div>
                <dt>{t('建议', 'Recommendation')}</dt>
                <dd>{detail.score?.recommendation ?? '—'}</dd>
              </div>
              <div>
                <dt>{t('交付 / 资助类型', 'Delivery / Grant type')}</dt>
                <dd>{detail.deliveryType ?? '—'}</dd>
              </div>
            </dl>
            <h3>{t('技能与资质标签', 'Skills & eligibility tags')}</h3>
            <div className="safe-values">
              {detail.skills.map((value, index) => (
                <code key={index}>{safe(value)}</code>
              ))}
            </div>
            {detail.score && (
              <>
                <h3>{t('评估', 'Evaluation')}</h3>
                <p>{detail.score.reason}</p>
                <p>
                  {t('硬性过滤', 'Hard filter')}:{' '}
                  {detail.score.hardFilterPassed ? t('通过', 'passed') : t('未通过', 'failed')}
                </p>
                <div className="safe-values">
                  {detail.score.disqualifiers.map((value, index) => (
                    <code key={index}>{safe(value)}</code>
                  ))}
                </div>
              </>
            )}
            <h3>{t('只读行动载荷', 'Read-only action payload')}</h3>
            {detailError && (
              <div className="product-state" role="alert">
                <p>{detailError}</p>
              </div>
            )}
            {payload && (
              <>
                <p className="approval-note">
                  {t(
                    '必须由用户人工批准；FlowTracer 不会执行、报价、沟通或付款。',
                    'Human approval is required. FlowTracer cannot execute, quote, communicate or pay.',
                  )}
                </p>
                <dl className="detail-facts">
                  <div>
                    <dt>Version</dt>
                    <dd>{payload.payloadVersion}</dd>
                  </div>
                  <div>
                    <dt>Hash</dt>
                    <dd>{payload.payloadHash}</dd>
                  </div>
                  <div>
                    <dt>Generated</dt>
                    <dd>{payload.generatedAt}</dd>
                  </div>
                </dl>
                <pre className="payload-code">{JSON.stringify(payload.payload, null, 2)}</pre>
              </>
            )}
          </article>
        )}
      </section>
    );
  }

  const hasQuickActive =
    filters.recommendation !== '' ||
    filters.deadline !== '' ||
    filters.deadlineAfter !== '' ||
    filters.status !== '';

  return (
    <section className="product-page" aria-labelledby="opp-heading">
      <span className="eyebrow">FLOWTRACER / OPPORTUNITIES</span>
      <h1 id="opp-heading">{t('机会', 'Opportunities')}</h1>
      <p className="page-summary">
        {t(
          '政策补贴、公开招投标与资助机会的实时事实、紧急度评分与只读复核载荷。',
          'Live policy, tender & grant facts, deadline urgency scores, and read-only review payloads.',
        )}
      </p>
      <div className="opp-quick-bar" role="group" aria-label={t('快捷筛选', 'Quick filters')}>
        <button
          type="button"
          className={`opp-pill${!hasQuickActive ? ' active' : ''}`}
          aria-pressed={!hasQuickActive}
          onClick={() => applyQuickFilter({ ...filters, status: '', recommendation: '', deadline: '', deadlineAfter: '' }, null)}
        >
          {t('全部机会', 'All opportunities')}
        </button>
        <button
          type="button"
          className={`opp-pill${filters.recommendation === 'act_now' ? ' active' : ''}`}
          aria-pressed={filters.recommendation === 'act_now'}
          onClick={() => toggleRecommendationPill('act_now')}
        >
          {t('立即行动 · act_now', 'Act now')}
        </button>
        <button
          type="button"
          className={`opp-pill${filters.recommendation === 'review' ? ' active' : ''}`}
          aria-pressed={filters.recommendation === 'review'}
          onClick={() => toggleRecommendationPill('review')}
        >
          {t('人工复核 · review', 'Review')}
        </button>
        <button
          type="button"
          className={`opp-pill${deadlinePreset === 7 ? ' active' : ''}`}
          aria-pressed={deadlinePreset === 7}
          onClick={() => toggleDeadlinePill(7)}
        >
          {t('7 天内截止', 'Due in 7d')}
        </button>
        <button
          type="button"
          className={`opp-pill${deadlinePreset === 30 ? ' active' : ''}`}
          aria-pressed={deadlinePreset === 30}
          onClick={() => toggleDeadlinePill(30)}
        >
          {t('30 天内截止', 'Due in 30d')}
        </button>
        <button
          type="button"
          className={`opp-pill${filters.status === 'active' ? ' active' : ''}`}
          aria-pressed={filters.status === 'active'}
          onClick={toggleActiveOnly}
        >
          {t('仅看有效', 'Active only')}
        </button>
      </div>
      <form className="product-filters" onSubmit={apply}>
        <label>
          Radar
          <select value={draft.radarId} onChange={e => setDraft(v => ({ ...v, radarId: e.target.value }))}>
            <option value="">{t('全部', 'All')}</option>
            {radars.map(r => (
              <option key={r.id} value={r.id}>
                {r.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t('状态', 'Status')}
          <select
            value={draft.status}
            onChange={e => setDraft(v => ({ ...v, status: e.target.value as Filters['status'] }))}
          >
            <option value="">{t('全部', 'All')}</option>
            {['active', 'expired', 'removed', 'rejected'].map(v => (
              <option key={v}>{v}</option>
            ))}
          </select>
        </label>
        <label>
          {t('建议', 'Recommendation')}
          <select
            value={draft.recommendation}
            onChange={e => setDraft(v => ({ ...v, recommendation: e.target.value as Filters['recommendation'] }))}
          >
            <option value="">{t('全部', 'All')}</option>
            {['act_now', 'review', 'watch', 'dismiss'].map(v => (
              <option key={v}>{v}</option>
            ))}
          </select>
        </label>
        <label>
          {t('最低分', 'Min score')}
          <input
            type="number"
            min="0"
            max="100"
            step="0.1"
            value={draft.minScore}
            onChange={e => setDraft(v => ({ ...v, minScore: e.target.value }))}
          />
        </label>
        <label>
          {t('货币', 'Currency')}
          <input
            maxLength={3}
            placeholder="CNY / USD"
            value={draft.currency}
            onChange={e => setDraft(v => ({ ...v, currency: e.target.value.toUpperCase() }))}
          />
        </label>
        <label>
          {t('截止不晚于', 'Deadline no later than')}
          <input
            type="datetime-local"
            value={draft.deadline}
            onChange={e => {
              setDeadlinePreset(null);
              setDraft(v => ({ ...v, deadline: e.target.value, deadlineAfter: '' }));
            }}
          />
        </label>
        <button className="text-button">{t('应用筛选', 'Apply')}</button>
      </form>
      {error && (
        <div className="product-state" role="alert">
          <p>{error}</p>
          <button className="text-button" onClick={() => setRetry(v => v + 1)}>
            {t('重试', 'Retry')}
          </button>
        </div>
      )}
      {loading ? (
        <p role="status">{t('正在载入机会…', 'Loading opportunities…')}</p>
      ) : !error && data?.items.length === 0 ? (
        <p className="product-state">{t('暂无匹配机会。', 'No matching opportunities.')}</p>
      ) : (
        !error &&
        data && (
          <>
            <ul className="product-list">
              {data.items.map(item => {
                const badge = getDeadlineBadge(item.deadline, item.status, t);
                const budget = formatBudget(item.budgetMin, item.budgetMax, item.currency, t);
                return (
                  <li key={item.id}>
                    <button
                      className="product-row"
                      ref={node => {
                        if (node) triggers.current.set(item.id, node);
                        else triggers.current.delete(item.id);
                      }}
                      onClick={() => void open(item.id)}
                    >
                      <strong>{item.title}</strong>
                      <span className="opp-score">{item.score?.overallScore ?? '—'}</span>
                      <span className="opp-row-meta">
                        <small>
                          {item.status} · {item.score?.recommendation ?? 'unscored'} · {budget}
                          {item.platform ? ` · ${item.platform}` : ''}
                        </small>
                        <span className="opp-badge-row">
                          {item.score?.recommendation === 'act_now' && (
                            <span className="opp-badge opp-badge-act_now">{t('立即行动', 'Act now')}</span>
                          )}
                          {item.score?.recommendation === 'review' && (
                            <span className="opp-badge opp-badge-review">{t('待复核', 'Review')}</span>
                          )}
                          {badge && (
                            <span className={`opp-badge opp-badge-${badge.tone}`}>
                              {badge.label} ({badge.dateText})
                            </span>
                          )}
                        </span>
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
            <nav className="product-pages">
              <button disabled={page === 1 || loading} onClick={() => setPage(v => v - 1)}>
                {t('上一页', 'Previous')}
              </button>
              <span>
                {page} / {Math.max(1, Math.ceil(data.total / data.pageSize))}
              </span>
              <button disabled={loading || page * data.pageSize >= data.total} onClick={() => setPage(v => v + 1)}>
                {t('下一页', 'Next')}
              </button>
            </nav>
          </>
        )
      )}
    </section>
  );
}
