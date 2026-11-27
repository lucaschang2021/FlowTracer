import { useEffect, useRef, useState } from 'react';
import { desktopApi, errorMessage } from '../../api/desktop';
import type {
  AccountRequest,
  PresetApplyResult,
  PresetCatalog,
  PresetLanguage,
  PresetRegion,
} from '../../api/product';
import { usePreferences } from '../../app/Preferences';
import '../memory/product.css';

type Props = {
  owner: string;
  request: AccountRequest;
  onApplied: (radarId?: string) => Promise<void>;
  onClose: () => void;
};

const REGION_OPTIONS: Array<{ value: '' | PresetRegion; zh: string; en: string }> = [
  { value: '', zh: '全部区域', en: 'All regions' },
  { value: 'cn', zh: '中国 (CN)', en: 'China (CN)' },
  { value: 'us', zh: '美国 (US)', en: 'United States (US)' },
  { value: 'eu', zh: '欧盟 (EU)', en: 'European Union (EU)' },
  { value: 'un', zh: '联合国 (UN)', en: 'United Nations (UN)' },
  { value: 'global', zh: '全球 (Global)', en: 'Global' },
];

const LANGUAGE_OPTIONS: Array<{ value: '' | PresetLanguage; zh: string; en: string }> = [
  { value: '', zh: '全部语言', en: 'All languages' },
  { value: 'zh', zh: '中文 (zh)', en: 'Chinese (zh)' },
  { value: 'en', zh: '英文 (en)', en: 'English (en)' },
  { value: 'bilingual', zh: '双语 (bilingual)', en: 'Bilingual' },
];

const APPLY_LANGUAGE_OPTIONS: Array<{ value: PresetLanguage; zh: string; en: string }> = [
  { value: 'bilingual', zh: '双语（推荐）', en: 'Bilingual (recommended)' },
  { value: 'zh', zh: '仅中文', en: 'Chinese only' },
  { value: 'en', zh: '仅英文', en: 'English only' },
];

const message = (value: unknown) => {
  const e = errorMessage(value);
  return e.requestId ? `${e.message} · request ${e.requestId}` : e.message;
};

function safeHost(rawUrl: string): string {
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === 'https:' || parsed.protocol === 'http:' ? parsed.hostname : rawUrl;
  } catch {
    return rawUrl;
  }
}

export function PresetCatalogPanel({ owner, request, onApplied, onClose }: Props) {
  const { locale, t } = usePreferences();
  const [region, setRegion] = useState<'' | PresetRegion>('');
  const [langFilter, setLangFilter] = useState<'' | PresetLanguage>('');
  const [applyLanguage, setApplyLanguage] = useState<PresetLanguage>('bilingual');
  const [catalog, setCatalog] = useState<PresetCatalog | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [applyingId, setApplyingId] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, PresetApplyResult>>({});
  const [notice, setNotice] = useState('');

  const panel = useRef<HTMLElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const lastFocused = useRef<HTMLElement | null>(null);
  const mounted = useRef(true);
  const gen = useRef(0);
  const applyingRef = useRef(false);

  const focusable = () =>
    Array.from(
      panel.current?.querySelectorAll<HTMLElement>(
        'button:not([disabled]),input:not([disabled]),select:not([disabled]),[tabindex]:not([tabindex="-1"])',
      ) ?? [],
    );

  useEffect(() => {
    mounted.current = true;
    requestAnimationFrame(() => closeButton.current?.focus());
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    const dialog = panel.current;
    const guard = (event: FocusEvent) => {
      if (!dialog) return;
      if (event.target instanceof HTMLElement && dialog.contains(event.target)) {
        lastFocused.current = event.target;
        return;
      }
      const items = focusable();
      (lastFocused.current && items.includes(lastFocused.current) ? lastFocused.current : items[0])?.focus();
    };
    document.addEventListener('focusin', guard);
    return () => document.removeEventListener('focusin', guard);
  }, []);

  useEffect(() => {
    const id = ++gen.current;
    setLoading(true);
    setError('');
    void request(() =>
      desktopApi.presets({
        region: region || null,
        language: langFilter || null,
      }),
    )
      .then(value => {
        if (mounted.current && id === gen.current) setCatalog(value);
      })
      .catch(err => {
        if (mounted.current && id === gen.current) setError(message(err));
      })
      .finally(() => {
        if (mounted.current && id === gen.current) setLoading(false);
      });
    return () => {
      gen.current += 1;
    };
  }, [owner, region, langFilter, retry, request]);

  const keydown = (event: React.KeyboardEvent<HTMLElement>) => {
    if (event.key === 'Escape') {
      if (applyingRef.current) return;
      event.preventDefault();
      onClose();
      return;
    }
    if (event.key !== 'Tab') return;
    const items = focusable();
    if (!items.length) {
      event.preventDefault();
      return;
    }
    const first = items[0];
    const last = items.at(-1)!;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  const applyPreset = async (presetId: string) => {
    if (applyingRef.current) return;
    applyingRef.current = true;
    setApplyingId(presetId);
    setError('');
    setNotice('');
    try {
      const outcome = await request(() => desktopApi.applyPreset(presetId, applyLanguage));
      if (!mounted.current) return;
      setResults(prev => ({ ...prev, [presetId]: outcome }));
      setNotice(
        t(
          `已导入「${outcome.radarName}」：新建 ${outcome.sourcesCreated} 个来源、复用 ${outcome.sourcesReused} 个、绑定 ${outcome.sourcesBound} 个。`,
          `Imported “${outcome.radarName}”: ${outcome.sourcesCreated} created, ${outcome.sourcesReused} reused, ${outcome.sourcesBound} bound.`,
        ),
      );
      await onApplied(outcome.radarId);
    } catch (err) {
      if (mounted.current) setError(message(err));
    } finally {
      applyingRef.current = false;
      if (mounted.current) setApplyingId(null);
    }
  };

  const importedCount = Object.keys(results).length;

  return (
    <div
      className="radar-create-scrim"
      data-ui
      onClick={event => {
        if (event.target === event.currentTarget && !applyingRef.current) onClose();
      }}
    >
      <section
        ref={panel}
        className="radar-create-panel preset-catalog-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="preset-panel-title"
        onKeyDown={keydown}
      >
        <button
          ref={closeButton}
          className="panel-close icon-button"
          aria-label={t('关闭官方模板库', 'Close official preset catalog')}
          disabled={applyingId !== null}
          onClick={onClose}
        >
          ×
        </button>
        <span className="eyebrow">FLOWTRACER / PRESETS</span>
        <h2 id="preset-panel-title">{t('政策 / 招投标 / 基金官方模板库', 'Policy, Tender & Grant Preset Gallery')}</h2>
        <p className="preset-subtitle">
          {t(
            '一键导入官方公开政策库、公共采购招投标与科研资助雷达及对应数据源；重复导入自动复用，不会重复创建。',
            'Import official policy portals, public tenders, and research grant Radars with curated sources in one click. Re-applying safely reuses existing Radars and sources.',
          )}
        </p>

        <div className="preset-toolbar">
          <label>
            {t('区域筛选', 'Region')}
            <select value={region} onChange={e => setRegion(e.target.value as '' | PresetRegion)} disabled={applyingId !== null}>
              {REGION_OPTIONS.map(opt => (
                <option key={opt.value || 'all'} value={opt.value}>
                  {t(opt.zh, opt.en)}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t('模板语言', 'Template language')}
            <select
              value={langFilter}
              onChange={e => setLangFilter(e.target.value as '' | PresetLanguage)}
              disabled={applyingId !== null}
            >
              {LANGUAGE_OPTIONS.map(opt => (
                <option key={opt.value || 'all'} value={opt.value}>
                  {t(opt.zh, opt.en)}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t('导入雷达语言', 'Import language')}
            <select
              value={applyLanguage}
              onChange={e => setApplyLanguage(e.target.value as PresetLanguage)}
              disabled={applyingId !== null}
            >
              {APPLY_LANGUAGE_OPTIONS.map(opt => (
                <option key={opt.value} value={opt.value}>
                  {t(opt.zh, opt.en)}
                </option>
              ))}
            </select>
          </label>
        </div>

        {notice && (
          <div className="preset-notice" role="status" aria-live="polite">
            <span>{notice}</span>
            {importedCount > 0 && (
              <button type="button" className="text-button" onClick={onClose}>
                {t('返回星图查看', 'View on star map')}
              </button>
            )}
          </div>
        )}

        {error && (
          <div className="product-state" role="alert">
            <p>{error}</p>
            <button type="button" className="text-button" onClick={() => setRetry(v => v + 1)}>
              {t('重试', 'Retry')}
            </button>
          </div>
        )}

        {loading ? (
          <p role="status">{t('正在载入官方模板…', 'Loading official templates…')}</p>
        ) : !error && catalog && catalog.items.length === 0 ? (
          <p className="product-state">{t('当前筛选条件下没有匹配模板。', 'No templates match the selected filters.')}</p>
        ) : (
          !error &&
          catalog && (
            <ul className="preset-grid">
              {catalog.items.map(preset => {
                const primaryName = locale === 'en' ? preset.nameEn : preset.nameZh;
                const secondaryName = locale === 'en' ? preset.nameZh : preset.nameEn;
                const description = locale === 'en' ? preset.descriptionEn : preset.descriptionZh;
                const applied = results[preset.id];
                const isApplying = applyingId === preset.id;
                return (
                  <li key={preset.id} className="preset-card">
                    <header className="preset-card-head">
                      <div>
                        <h3>{primaryName}</h3>
                        <small className="preset-secondary">{secondaryName}</small>
                      </div>
                      <span className="opp-badge-row">
                        <span className="opp-badge">{preset.region.toUpperCase()}</span>
                        <span className="opp-badge">{preset.language}</span>
                        <span className="opp-badge opp-badge-review">{preset.radarType}</span>
                      </span>
                    </header>
                    <p className="preset-desc">{description}</p>
                    <div className="tag-row">
                      {preset.keywords.slice(0, 6).map(keyword => (
                        <span key={keyword}>{keyword}</span>
                      ))}
                    </div>
                    <div className="preset-sources">
                      <small>
                        {t(
                          `包含 ${preset.sources.length} 个官方公开来源`,
                          `Includes ${preset.sources.length} official public sources`,
                        )}
                      </small>
                      <ul>
                        {preset.sources.map(source => (
                          <li key={source.id}>
                            <span>{locale === 'en' ? source.nameEn : source.nameZh}</span>
                            <small>
                              {source.sourceType.toUpperCase()} · {source.sourceFamily} · {safeHost(source.url)} ·{' '}
                              {source.pollIntervalMinutes}m
                            </small>
                          </li>
                        ))}
                      </ul>
                    </div>
                    <footer className="preset-card-footer">
                      <button
                        type="button"
                        className="text-button"
                        disabled={applyingId !== null}
                        onClick={() => void applyPreset(preset.id)}
                      >
                        {isApplying
                          ? t('正在导入…', 'Importing…')
                          : applied
                            ? t('再次同步模板', 'Re-sync template')
                            : t('导入并创建雷达', 'Import Radar & Sources')}
                      </button>
                      {applied && (
                        <small className="preset-applied-summary">
                          {t(
                            `新建 ${applied.sourcesCreated} · 复用 ${applied.sourcesReused} · 绑定 ${applied.sourcesBound}`,
                            `Created ${applied.sourcesCreated} · reused ${applied.sourcesReused} · bound ${applied.sourcesBound}`,
                          )}
                        </small>
                      )}
                    </footer>
                  </li>
                );
              })}
            </ul>
          )
        )}
      </section>
    </div>
  );
}
