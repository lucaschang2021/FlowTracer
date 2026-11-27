import { useEffect, useRef, useState } from 'react';
import { errorMessage, isDesktopBridge } from '../../api/desktop';
import type {
  CollectionQueued,
  CollectionRun,
  CollectionRunPage,
  SourceCreateInput,
  SourceFamily,
  SourcePage,
  SourceRecord,
} from '../../api/desktop';
import { usePreferences } from '../../app/Preferences';
import '../memory/product.css';

type Props = {
  radarId: string;
  radarName: string;
  onClose: () => void;
  onLoad: (id: string, allPage: number, boundPage: number) => Promise<{ all: SourcePage; bound: SourcePage }>;
  onCreate: (input: SourceCreateInput) => Promise<SourceRecord>;
  onBind: (radar: string, source: string) => Promise<void>;
  onUnbind: (radar: string, source: string) => Promise<void>;
  onCollect: (source: string, key: string) => Promise<CollectionQueued>;
  onRun: (run: string, source: string) => Promise<CollectionRun>;
  onSourceRuns?: (source: string) => Promise<CollectionRunPage>;
  onRetryRun?: (runId: string) => Promise<CollectionQueued>;
  onOpenOpportunities?: (radarId: string) => void;
};

const SOURCE_FAMILY_OPTIONS: Array<{ value: SourceFamily; zh: string; en: string }> = [
  { value: 'generic_web', zh: '通用网页 (generic_web)', en: 'Generic web (generic_web)' },
  { value: 'policy', zh: '政策与监管公告 (policy)', en: 'Policy & regulatory (policy)' },
  { value: 'opportunity', zh: '招投标与资助机会 (opportunity)', en: 'Tenders & grants (opportunity)' },
  { value: 'academic', zh: '学术与科研基金 (academic)', en: 'Academic & research grants (academic)' },
  { value: 'finance', zh: '金融与产业市场 (finance)', en: 'Finance & markets (finance)' },
  { value: 'corporate', zh: '企业与机构公告 (corporate)', en: 'Corporate disclosures (corporate)' },
  { value: 'technology', zh: '技术与行业标准 (technology)', en: 'Technology & standards (technology)' },
  { value: 'community', zh: '行业社区 (community)', en: 'Community (community)' },
  { value: 'event', zh: '峰会与活动 (event)', en: 'Events (event)' },
];

const terminal = new Set(['succeeded', 'partial', 'failed']);

function formatRunTime(iso?: string | null): string {
  if (!iso) return '—';
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return iso;
  return new Date(ts).toLocaleString(undefined, {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

function runTimestamp(run: CollectionRun): string {
  return formatRunTime(run.finishedAt ?? run.updatedAt ?? run.startedAt ?? run.createdAt);
}

function formatRunStatus(status: CollectionRun['status'], t: (zh: string, en: string) => string): string {
  switch (status) {
    case 'queued':
      return t('已排队 (queued)', 'Queued');
    case 'running':
      return t('采集中 (running)', 'Running');
    case 'succeeded':
      return t('已完成 (succeeded)', 'Succeeded');
    case 'partial':
      return t('部分入库 (partial)', 'Partial');
    case 'failed':
      return t('连接失败 (failed)', 'Failed');
  }
}

function formatRunCounts(run: CollectionRun, t: (zh: string, en: string) => string): string {
  if (run.status === 'failed' && run.fetchedCount === 0) {
    return t('连接失败，本次未抓到条目', 'Connection failed before any entries were fetched');
  }
  const zh = [`抓取 ${run.fetchedCount} 条`, `入库 ${run.createdCount} 条`];
  const en = [`Fetched ${run.fetchedCount}`, `ingested ${run.createdCount}`];
  if (run.duplicateCount > 0) {
    zh.push(`重复 ${run.duplicateCount} 条`);
    en.push(`duplicates ${run.duplicateCount}`);
  }
  if (run.failedCount > 0 || run.status === 'partial') {
    zh.push(`跳过 ${run.failedCount} 条`);
    en.push(`skipped ${run.failedCount}`);
  }
  return t(zh.join('，'), en.join(', '));
}

function formatAnalysisLine(run: CollectionRun, t: (zh: string, en: string) => string): string | null {
  if (!terminal.has(run.status)) {
    return t('分析数量将在本次采集完成后按实际结果显示。', 'Analysis counts will appear once collection completes.');
  }
  if (run.status === 'failed' && run.createdCount === 0) return null;
  const analyzed = run.analyzedCount ?? 0;
  const scored = run.scoredOpportunityCount ?? 0;
  return t(
    `实际分析：已完成信号分析 ${analyzed} 条 · 已评分机会 ${scored} 条`,
    `Actual analysis: ${analyzed} signals analyzed · ${scored} opportunities scored`,
  );
}

export function SourceCollectPanel({
  radarId,
  radarName,
  onClose,
  onLoad,
  onCreate,
  onBind,
  onUnbind,
  onCollect,
  onRun,
  onSourceRuns,
  onRetryRun,
  onOpenOpportunities,
}: Props) {
  const { t } = usePreferences();
  const showSourceFamily = !isDesktopBridge();
  const [all, setAll] = useState<SourceRecord[]>([]);
  const [bound, setBound] = useState<SourceRecord[]>([]);
  const [latestRuns, setLatestRuns] = useState<Record<string, CollectionRun>>({});
  const [allPage, setAllPage] = useState(1);
  const [boundPage, setBoundPage] = useState(1);
  const [allTotal, setAllTotal] = useState(0);
  const [boundTotal, setBoundTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState('');
  const [kind, setKind] = useState<'rss' | 'url'>('rss');
  const [family, setFamily] = useState<SourceFamily>('generic_web');
  const [url, setUrl] = useState('');
  const [interval, setIntervalValue] = useState('60');
  const [created, setCreated] = useState<SourceRecord | null>(null);
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [run, setRun] = useState<CollectionRun | null>(null);
  const [collectSource, setCollectSource] = useState<string | null>(null);
  const [pollActive, setPollActive] = useState(false);

  const panel = useRef<HTMLElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const last = useRef<HTMLElement | null>(null);
  const mounted = useRef(true);
  const pending = useRef(false);
  const collectPending = useRef(false);
  const timer = useRef<number | null>(null);
  const started = useRef(0);
  const delay = useRef(2000);
  const pollGeneration = useRef(0);
  const runsGeneration = useRef(0);
  const polling = useRef(false);
  const activeRun = useRef<{ runId: string; sourceId: string } | null>(null);
  const intent = useRef<{ sourceId: string; key: string; retryable: boolean } | null>(null);
  const loadRef = useRef(onLoad);
  loadRef.current = onLoad;
  const runRef = useRef(onRun);
  runRef.current = onRun;
  const sourceRunsRef = useRef(onSourceRuns);
  sourceRunsRef.current = onSourceRuns;

  const focusable = () =>
    Array.from(
      panel.current?.querySelectorAll<HTMLElement>(
        'button:not([disabled]),input:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])',
      ) ?? [],
    );

  const fetchLatestRuns = async (sources: SourceRecord[]) => {
    const loader = sourceRunsRef.current;
    if (!loader || !sources.length) return;
    const generation = ++runsGeneration.current;
    const settled = await Promise.allSettled(
      sources.map(async source => {
        const page = await loader(source.id);
        return [source.id, page.items[0] ?? null] as const;
      }),
    );
    if (!mounted.current || generation !== runsGeneration.current) return;
    const next: Record<string, CollectionRun> = {};
    for (const entry of settled) {
      if (entry.status === 'fulfilled' && entry.value[1]) {
        next[entry.value[0]] = entry.value[1];
      }
    }
    setLatestRuns(prev => ({ ...prev, ...next }));
  };

  const apply = (v: { all: SourcePage; bound: SourcePage }) => {
    setAll(v.all.items);
    setBound(v.bound.items);
    setAllTotal(v.all.total);
    setBoundTotal(v.bound.total);
    setSelected(v.all.items.find(x => !v.bound.items.some(y => y.id === x.id))?.id ?? '');
    void fetchLatestRuns(v.bound.items);
  };

  useEffect(() => {
    let disposed = false;
    mounted.current = true;
    void loadRef
      .current(radarId, 1, 1)
      .then(v => {
        if (!disposed) {
          apply(v);
          setLoading(false);
          requestAnimationFrame(() => close.current?.focus());
        }
      })
      .catch(e => {
        if (!disposed) {
          setError(e instanceof Error ? e.message : errorMessage(e).message);
          setLoading(false);
        }
      });
    return () => {
      disposed = true;
      mounted.current = false;
      pollGeneration.current += 1;
      runsGeneration.current += 1;
      polling.current = false;
      activeRun.current = null;
      if (timer.current !== null) clearTimeout(timer.current);
      timer.current = null;
    };
  }, [radarId]);

  useEffect(() => {
    const dialog = panel.current;
    const guard = (e: FocusEvent) => {
      if (!dialog) return;
      if (e.target instanceof HTMLElement && dialog.contains(e.target)) {
        last.current = e.target;
        return;
      }
      const items = focusable();
      (last.current && items.includes(last.current) ? last.current : items[0])?.focus();
    };
    document.addEventListener('focusin', guard);
    return () => document.removeEventListener('focusin', guard);
  }, []);

  const invalidatePoll = (clearActive = true) => {
    pollGeneration.current += 1;
    polling.current = false;
    if (timer.current !== null) clearTimeout(timer.current);
    timer.current = null;
    if (clearActive) {
      activeRun.current = null;
      if (mounted.current) setPollActive(false);
    }
  };

  const closePanel = () => {
    invalidatePoll();
    onClose();
  };

  const keydown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (e.key === 'Escape') {
      if (pending.current || collectPending.current) return;
      e.preventDefault();
      closePanel();
      return;
    }
    if (e.key !== 'Tab') return;
    const items = focusable();
    if (!items.length) {
      e.preventDefault();
      return;
    }
    const a = items[0];
    const z = items.at(-1)!;
    if (e.shiftKey && document.activeElement === a) {
      e.preventDefault();
      z.focus();
    } else if (!e.shiftKey && document.activeElement === z) {
      e.preventDefault();
      a.focus();
    }
  };

  const message = (e: unknown) => (e instanceof Error ? e.message : errorMessage(e).message);
  const reload = async (a = allPage, b = boundPage) => {
    const v = await onLoad(radarId, a, b);
    if (mounted.current) apply(v);
  };
  const pageTo = async (pageKind: 'all' | 'bound', value: number) => {
    const a = pageKind === 'all' ? value : allPage;
    const b = pageKind === 'bound' ? value : boundPage;
    setError('');
    try {
      await reload(a, b);
      if (pageKind === 'all') setAllPage(value);
      else setBoundPage(value);
    } catch (e) {
      if (mounted.current) setError(message(e));
    }
  };

  const createBind = async (e: React.FormEvent) => {
    e.preventDefault();
    if (pending.current) return;
    const minutes = Number(interval);
    if (
      !name.trim() ||
      name.trim().length > 160 ||
      !url.trim() ||
      url.length > 2048 ||
      !Number.isInteger(minutes) ||
      minutes < 15 ||
      minutes > 10080
    ) {
      setError(t('请检查名称、URL 与 15–10080 分钟的整数间隔。', 'Check name, URL, and an integer interval from 15–10080 minutes.'));
      return;
    }
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      const source =
        created ??
        (await onCreate({
          name: name.trim(),
          sourceType: kind,
          url: url.trim(),
          pollIntervalMinutes: minutes,
          ...(showSourceFamily ? { sourceFamily: family } : {}),
        }));
      if (!created && mounted.current) setCreated(source);
      await onBind(radarId, source.id);
      if (mounted.current) {
        setCreated(null);
        setName('');
        setUrl('');
        setFamily('generic_web');
        await reload();
      }
    } catch (e) {
      if (mounted.current) setError(message(e));
    } finally {
      pending.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const bind = async (source = selected, remove = false) => {
    if (!source || pending.current) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      await (remove ? onUnbind(radarId, source) : onBind(radarId, source));
      await reload();
    } catch (e) {
      if (mounted.current) setError(message(e));
    } finally {
      pending.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const poll = async (runId: string, sourceId: string, generation: number) => {
    if (
      !mounted.current ||
      generation !== pollGeneration.current ||
      activeRun.current?.runId !== runId ||
      activeRun.current.sourceId !== sourceId ||
      polling.current
    ) {
      return;
    }
    polling.current = true;
    try {
      const value = await runRef.current(runId, sourceId);
      if (
        !mounted.current ||
        generation !== pollGeneration.current ||
        activeRun.current?.runId !== runId ||
        activeRun.current.sourceId !== sourceId
      ) {
        return;
      }
      setRun(value);
      setLatestRuns(prev => ({ ...prev, [value.sourceId]: value }));
      setError('');
      if (terminal.has(value.status)) {
        activeRun.current = null;
        intent.current = null;
        setCollectSource(null);
        setPollActive(false);
        return;
      }
      if (Date.now() - started.current >= 300000) {
        setError(t('采集仍未结束。可手动查看最新状态；不会再次排队。', 'Collection is still pending. Check status manually; no new run will be queued.'));
        return;
      }
      const wait = delay.current;
      delay.current = Math.min(wait * 2, 10000);
      timer.current = window.setTimeout(() => {
        timer.current = null;
        void poll(runId, sourceId, generation);
      }, wait);
    } catch (e) {
      if (
        mounted.current &&
        generation === pollGeneration.current &&
        activeRun.current?.runId === runId &&
        activeRun.current.sourceId === sourceId
      ) {
        setError(message(e));
      }
    } finally {
      if (generation === pollGeneration.current) polling.current = false;
    }
  };

  const beginPoll = async (runId: string, sourceId: string) => {
    invalidatePoll();
    const generation = pollGeneration.current;
    activeRun.current = { runId, sourceId };
    setPollActive(true);
    started.current = Date.now();
    delay.current = 2000;
    await poll(runId, sourceId, generation);
  };

  const refreshRun = () => {
    const active = activeRun.current;
    if (active) {
      invalidatePoll(false);
      const generation = pollGeneration.current;
      void poll(active.runId, active.sourceId, generation);
      return;
    }
    if (!run) return;
    void runRef.current(run.id, run.sourceId).then(value => {
      if (!mounted.current) return;
      setRun(value);
      setLatestRuns(prev => ({ ...prev, [value.sourceId]: value }));
    }).catch(e => {
      if (mounted.current) setError(message(e));
    });
  };

  const collect = async (sourceId: string) => {
    if (collectPending.current || activeRun.current) return;
    collectPending.current = true;
    setBusy(true);
    setError('');
    const previous = intent.current;
    const current =
      previous?.sourceId === sourceId && previous.retryable
        ? previous
        : { sourceId, key: crypto.randomUUID(), retryable: true };
    intent.current = current;
    setCollectSource(sourceId);
    if (current !== previous) setRun(null);
    try {
      const queued = await onCollect(sourceId, current.key);
      current.retryable = false;
      if (!mounted.current) return;
      setRun({
        id: queued.runId,
        sourceId,
        status: queued.status,
        fetchedCount: 0,
        createdCount: 0,
        duplicateCount: 0,
        failedCount: 0,
      });
      await beginPoll(queued.runId, sourceId);
    } catch (e) {
      if (mounted.current) setError(message(e));
    } finally {
      collectPending.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const retryFailedRun = async (sourceId: string, failedRunId: string) => {
    if (collectPending.current || activeRun.current) return;
    if (!onRetryRun) {
      await collect(sourceId);
      return;
    }
    collectPending.current = true;
    setBusy(true);
    setError('');
    setCollectSource(sourceId);
    try {
      let queued: CollectionQueued;
      try {
        queued = await onRetryRun(failedRunId);
      } catch (retryErr) {
        const normalized = errorMessage(retryErr);
        if (normalized.status === 409) {
          queued = await onCollect(sourceId, crypto.randomUUID());
        } else {
          throw retryErr;
        }
      }
      if (!mounted.current) return;
      setRun({
        id: queued.runId,
        sourceId,
        status: queued.status,
        fetchedCount: 0,
        createdCount: 0,
        duplicateCount: 0,
        failedCount: 0,
      });
      await beginPoll(queued.runId, sourceId);
    } catch (e) {
      if (mounted.current) setError(message(e));
    } finally {
      collectPending.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const unbound = all.filter(x => !bound.some(y => y.id === x.id));
  const activeRunSource = run ? bound.find(s => s.id === run.sourceId) ?? all.find(s => s.id === run.sourceId) : null;
  const activeAnalysisLine = run ? formatAnalysisLine(run, t) : null;

  return (
    <div className="radar-create-scrim" data-ui>
      <section
        ref={panel}
        className="radar-create-panel source-collect-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="source-panel-title"
        onKeyDown={keydown}
      >
        <button
          ref={close}
          className="panel-close icon-button"
          aria-label={t('关闭来源与采集', 'Close Sources and collection')}
          disabled={busy}
          onClick={closePanel}
        >
          ×
        </button>
        <span className="eyebrow">FLOWTRACER / SOURCE</span>
        <h2 id="source-panel-title">{t('来源与采集', 'Sources and collection')}</h2>
        <p>
          {t(
            `管理“${radarName}”的真实来源；每次采集会分别列出抓取/入库/跳过条数与实际分析数量。`,
            `Manage live sources for “${radarName}”; each run reports fetched/ingested/skipped totals separately from actual analysis counts.`,
          )}
        </p>
        {loading ? (
          <p role="status">{t('正在载入真实来源…', 'Loading live sources…')}</p>
        ) : (
          <>
            <section>
              <h3>{t('已绑定来源', 'Bound sources')}</h3>
              {bound.length ? (
                bound.map(source => {
                  const latest = latestRuns[source.id];
                  const isFailed = latest?.status === 'failed';
                  return (
                    <div className="setting-row source-bound-row" key={source.id}>
                      <span className="source-bound-info">
                        <strong>{source.name}</strong>
                        <small>
                          {source.sourceType.toUpperCase()}
                          {source.sourceFamily ? ` · ${source.sourceFamily}` : ''} · {source.status}
                          {source.sourceType === 'api' ? ` · ${t('旧类型，不支持手动采集', 'Legacy type; collection unavailable')}` : ''}
                        </small>
                        {latest && isFailed && (
                          <small className="source-run-failed">
                            {t(
                              `最近失败：${runTimestamp(latest)} · ${latest.errorCode ?? 'failed'}${latest.errorMessage ? `（${latest.errorMessage}）` : ''}`,
                              `Last failed: ${runTimestamp(latest)} · ${latest.errorCode ?? 'failed'}${latest.errorMessage ? ` (${latest.errorMessage})` : ''}`,
                            )}
                          </small>
                        )}
                        {latest && !isFailed && (
                          <small className="source-run-meta">
                            {t(
                              `最近采集（${runTimestamp(latest)}）：${formatRunCounts(latest, t)}`,
                              `Last run (${runTimestamp(latest)}): ${formatRunCounts(latest, t)}`,
                            )}
                            {terminal.has(latest.status) &&
                            (latest.analyzedCount !== undefined || latest.scoredOpportunityCount !== undefined)
                              ? t(
                                  ` · 信号分析 ${latest.analyzedCount ?? 0} 条 · 机会评分 ${latest.scoredOpportunityCount ?? 0} 条`,
                                  ` · ${latest.analyzedCount ?? 0} analyzed · ${latest.scoredOpportunityCount ?? 0} scored`,
                                )
                              : ''}
                          </small>
                        )}
                      </span>
                      <div className="button-row">
                        {isFailed && latest ? (
                          <button
                            className="text-button"
                            disabled={busy || pollActive || source.sourceType === 'api'}
                            onClick={() => void retryFailedRun(source.id, latest.id)}
                          >
                            {t('重试采集', 'Retry collection')}
                          </button>
                        ) : (
                          <button
                            className="text-button"
                            disabled={busy || pollActive || source.sourceType === 'api'}
                            onClick={() => void collect(source.id)}
                          >
                            {collectSource === source.id && intent.current?.retryable && error
                              ? t('重试同次采集', 'Retry same collection')
                              : t('手动采集', 'Collect now')}
                          </button>
                        )}
                        <button className="text-button" disabled={busy} onClick={() => void bind(source.id, true)}>
                          {t('解绑', 'Unbind')}
                        </button>
                      </div>
                    </div>
                  );
                })
              ) : (
                <p className="muted">{t('尚未绑定来源。', 'No sources are bound.')}</p>
              )}
              {boundTotal > 20 && (
                <div className="button-row" aria-label={t('已绑定来源分页', 'Bound source pages')}>
                  <button
                    className="text-button"
                    disabled={busy || boundPage === 1}
                    onClick={() => void pageTo('bound', boundPage - 1)}
                  >
                    {t('上一页', 'Previous')}
                  </button>
                  <span>
                    {boundPage} / {Math.ceil(boundTotal / 20)}
                  </span>
                  <button
                    className="text-button"
                    disabled={busy || boundPage * 20 >= boundTotal}
                    onClick={() => void pageTo('bound', boundPage + 1)}
                  >
                    {t('下一页', 'Next')}
                  </button>
                </div>
              )}
            </section>
            {run && (
              <section className="run-summary-card" aria-live="polite">
                <h3>
                  {t('最近采集运行', 'Latest collection run')}
                  {activeRunSource ? ` · ${activeRunSource.name}` : ''}
                </h3>
                <p className="run-status-line">
                  <span className={`opp-badge${run.status === 'failed' ? ' opp-badge-dismiss' : run.status === 'partial' ? ' opp-badge-review' : ' opp-badge-act_now'}`}>
                    {formatRunStatus(run.status, t)}
                  </span>
                  {terminal.has(run.status) && (
                    <small>
                      {run.status === 'failed'
                        ? t(`最近失败时间：${runTimestamp(run)}`, `Failed at: ${runTimestamp(run)}`)
                        : t(`完成时间：${runTimestamp(run)}`, `Finished at: ${runTimestamp(run)}`)}
                    </small>
                  )}
                </p>
                <p className="run-counts-line">{formatRunCounts(run, t)}</p>
                {activeAnalysisLine && <p className="run-analysis-line">{activeAnalysisLine}</p>}
                {run.errorCode && (
                  <p className="source-run-failed">
                    {run.errorCode}: {run.errorMessage}
                  </p>
                )}
                <div className="button-row run-actions">
                  {run.status === 'failed' && (
                    <button
                      type="button"
                      className="text-button"
                      disabled={busy || pollActive}
                      onClick={() => void retryFailedRun(run.sourceId, run.id)}
                    >
                      {t('重试采集', 'Retry collection')}
                    </button>
                  )}
                  {(run.status === 'succeeded' || run.status === 'partial') && onOpenOpportunities && (
                    <button
                      type="button"
                      className="text-button"
                      onClick={() => {
                        invalidatePoll();
                        onOpenOpportunities(radarId);
                      }}
                    >
                      {t('前往机会页查看 →', 'View opportunities →')}
                    </button>
                  )}
                  <button type="button" className="text-button" disabled={busy} onClick={refreshRun}>
                    {t('查看最新状态', 'Check latest status')}
                  </button>
                </div>
              </section>
            )}
            <section>
              <h3>{t('绑定已有来源', 'Bind an existing source')}</h3>
              {unbound.length ? (
                <div className="button-row">
                  <select
                    aria-label={t('已有来源', 'Existing source')}
                    value={selected}
                    onChange={e => setSelected(e.target.value)}
                  >
                    {unbound.map(source => (
                      <option key={source.id} value={source.id}>
                        {source.name} ({source.sourceType})
                      </option>
                    ))}
                  </select>
                  <button className="text-button" disabled={busy || !selected} onClick={() => void bind()}>
                    {t('绑定', 'Bind')}
                  </button>
                </div>
              ) : (
                <p className="muted">{t('没有可绑定的其他来源。', 'No other sources are available.')}</p>
              )}
              {allTotal > 20 && (
                <div className="button-row" aria-label={t('全部来源分页', 'All source pages')}>
                  <button
                    className="text-button"
                    disabled={busy || allPage === 1}
                    onClick={() => void pageTo('all', allPage - 1)}
                  >
                    {t('上一页', 'Previous')}
                  </button>
                  <span>
                    {allPage} / {Math.ceil(allTotal / 20)}
                  </span>
                  <button
                    className="text-button"
                    disabled={busy || allPage * 20 >= allTotal}
                    onClick={() => void pageTo('all', allPage + 1)}
                  >
                    {t('下一页', 'Next')}
                  </button>
                </div>
              )}
            </section>
            <form onSubmit={e => void createBind(e)}>
              <h3>
                {created ? t('重试绑定已创建来源', 'Retry binding created source') : t('创建后绑定新来源', 'Create then bind a source')}
              </h3>
              {created ? (
                <p>
                  {t(
                    `“${created.name}”已创建；重试不会重复创建。`,
                    `“${created.name}” was created; retry will not create it again.`,
                  )}
                </p>
              ) : (
                <>
                  <div className="source-guidance">
                    <strong>{t('政策 / 招投标 / 资助来源建议', 'Policy / Tender / Grant source guidance')}</strong>
                    <p>
                      {t(
                        '优先配置官方公开 RSS 订阅或公告列表页（如政府政策发布栏、公共采购招投标平台、Grants.gov、EU Funding & Tenders、科研基金通知页）；选择对应来源分类（policy / opportunity / academic），使用无凭据的 HTTPS 链接，建议轮询间隔 60–360 分钟。',
                        'Prefer official public RSS feeds or announcement pages (government policy bulletins, public procurement portals, Grants.gov, EU Funding & Tenders, research funding notices). Choose the matching source family (policy / opportunity / academic), use credential-free HTTPS URLs, and poll every 60–360 minutes.',
                      )}
                    </p>
                  </div>
                  <label>
                    {t('来源名称', 'Source name')}
                    <input value={name} onChange={e => setName(e.target.value)} maxLength={160} required />
                  </label>
                  <label>
                    {t('来源类型', 'Source type')}
                    <select value={kind} onChange={e => setKind(e.target.value as 'rss' | 'url')}>
                      <option value="rss">RSS</option>
                      <option value="url">URL</option>
                    </select>
                  </label>
                  {showSourceFamily && (
                    <label>
                      {t('来源分类', 'Source family')}
                      <select value={family} onChange={e => setFamily(e.target.value as SourceFamily)}>
                        {SOURCE_FAMILY_OPTIONS.map(opt => (
                          <option key={opt.value} value={opt.value}>
                            {t(opt.zh, opt.en)}
                          </option>
                        ))}
                      </select>
                    </label>
                  )}
                  <label>
                    {t('来源 URL（不得包含用户名或密码）', 'Source URL (no username or password)')}
                    <input type="url" value={url} onChange={e => setUrl(e.target.value)} maxLength={2048} required />
                  </label>
                  <label>
                    {t('轮询间隔（分钟）', 'Polling interval (minutes)')}
                    <input
                      type="number"
                      min="15"
                      max="10080"
                      step="1"
                      value={interval}
                      onChange={e => setIntervalValue(e.target.value)}
                      required
                    />
                  </label>
                </>
              )}
              <button type="submit" className="text-button" disabled={busy}>
                {created ? t('重试绑定', 'Retry bind') : t('创建并绑定', 'Create and bind')}
              </button>
            </form>
            {error && (
              <p className="auth-error" role="alert">
                {error}
              </p>
            )}
          </>
        )}
      </section>
    </div>
  );
}
