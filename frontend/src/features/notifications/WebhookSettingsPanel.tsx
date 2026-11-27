import { useEffect, useRef, useState } from 'react';
import { desktopApi, errorMessage } from '../../api/desktop';
import type {
  AccountRequest,
  PresetLanguage,
  WebhookConfig,
  WebhookProvider,
  WebhookTestResult,
} from '../../api/product';
import { usePreferences } from '../../app/Preferences';
import '../memory/product.css';

type Props = {
  owner: string;
  request: AccountRequest;
};

const PROVIDERS: Array<{ value: WebhookProvider; zh: string; en: string; placeholder: string; hintZh?: string; hintEn?: string }> = [
  {
    value: 'serverchan',
    zh: '个人微信 · Server酱 (ServerChan)',
    en: 'Personal WeChat · ServerChan',
    placeholder: 'https://sctapi.ftqq.com/SCT你的SendKey.send',
    hintZh: '前往 sct.ftqq.com 微信扫码绑定后复制 SendKey，填入 https://sctapi.ftqq.com/{SendKey}.send（或 Server酱3 域名）即可直推个人微信。',
    hintEn: 'Sign in with WeChat at sct.ftqq.com, copy your SendKey, and enter https://sctapi.ftqq.com/{SendKey}.send.',
  },
  {
    value: 'pushplus',
    zh: '个人微信 · PushPlus 推送加',
    en: 'Personal WeChat · PushPlus',
    placeholder: 'https://www.pushplus.plus/send?token=你的Token',
    hintZh: '前往 pushplus.plus 微信登录获取 Token，填入 https://www.pushplus.plus/send?token={Token}（可附 &topic=群组码），系统自动转入 JSON 安全投递。',
    hintEn: 'Get your token at pushplus.plus and enter https://www.pushplus.plus/send?token={Token} (optional &topic=...).',
  },
  {
    value: 'wecom',
    zh: '企业微信机器人 (WeCom)',
    en: 'WeCom Bot',
    placeholder: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...',
    hintZh: '在企业微信群添加群机器人后复制 Webhook；开启企业微信「微信插件」后可在个人微信同步接收。',
    hintEn: 'Add a group bot in WeCom and paste its webhook URL; WeChat sync works via WeCom plugin.',
  },
  {
    value: 'feishu',
    zh: '飞书机器人 (Feishu)',
    en: 'Feishu Bot',
    placeholder: 'https://open.feishu.cn/open-apis/bot/v2/hook/...',
  },
  {
    value: 'dingtalk',
    zh: '钉钉机器人 (DingTalk)',
    en: 'DingTalk Bot',
    placeholder: 'https://oapi.dingtalk.com/robot/send?access_token=...',
  },
  {
    value: 'slack',
    zh: 'Slack Incoming Webhook',
    en: 'Slack Incoming Webhook',
    placeholder: 'https://hooks.slack.com/services/...',
  },
  {
    value: 'discord',
    zh: 'Discord Webhook',
    en: 'Discord Webhook',
    placeholder: 'https://discord.com/api/webhooks/...',
  },
  {
    value: 'generic',
    zh: '通用 HTTPS JSON Webhook',
    en: 'Generic HTTPS JSON Webhook',
    placeholder: 'https://hooks.example.com/flowtracer',
  },
];

const LANGUAGES: Array<{ value: PresetLanguage; zh: string; en: string }> = [
  { value: 'bilingual', zh: '中英双语 (bilingual)', en: 'Bilingual (CN/EN)' },
  { value: 'zh', zh: '仅中文 (zh)', en: 'Chinese (zh)' },
  { value: 'en', zh: '仅英文 (en)', en: 'English (en)' },
];

const message = (value: unknown) => {
  const e = errorMessage(value);
  return e.requestId ? `${e.message} · request ${e.requestId}` : e.message;
};

function validateHttpsWebhookUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw);
    return parsed.protocol === 'https:' && !parsed.username && !parsed.password && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

export function WebhookSettingsPanel({ owner, request }: Props) {
  const { t } = usePreferences();
  const [config, setConfig] = useState<WebhookConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [provider, setProvider] = useState<WebhookProvider>('feishu');
  const [webhookUrl, setWebhookUrl] = useState('');
  const [language, setLanguage] = useState<PresetLanguage>('bilingual');
  const [minScore, setMinScore] = useState('75');
  const [enabled, setEnabled] = useState(true);
  const [dailyDigestEnabled, setDailyDigestEnabled] = useState(true);
  const [busy, setBusy] = useState<'' | 'save' | 'test' | 'delete'>('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [testOutcome, setTestOutcome] = useState<WebhookTestResult | null>(null);
  const [reloadTick, setReloadTick] = useState(0);

  const gen = useRef(0);
  const mounted = useRef(true);

  const hydrate = (next: WebhookConfig) => {
    setConfig(next);
    if (next.provider) setProvider(next.provider);
    setLanguage(next.language);
    setMinScore(String(next.minScore));
    setEnabled(next.enabled);
    setDailyDigestEnabled(next.dailyDigestEnabled);
  };

  useEffect(() => {
    mounted.current = true;
    const id = ++gen.current;
    setLoading(true);
    setError('');
    void request(() => desktopApi.webhookConfig())
      .then(value => {
        if (mounted.current && id === gen.current) hydrate(value);
      })
      .catch(err => {
        if (mounted.current && id === gen.current) setError(message(err));
      })
      .finally(() => {
        if (mounted.current && id === gen.current) setLoading(false);
      });
    return () => {
      mounted.current = false;
      gen.current += 1;
    };
  }, [owner, request, reloadTick]);

  const currentProviderMeta = PROVIDERS.find(item => item.value === provider) ?? PROVIDERS[0];

  const handleSave = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy) return;
    const trimmedUrl = webhookUrl.trim();
    const scoreNum = Number(minScore);
    if (!Number.isInteger(scoreNum) || scoreNum < 0 || scoreNum > 100) {
      setError(t('推送阈值必须是 0–100 的整数。', 'Minimum score must be an integer from 0 to 100.'));
      return;
    }
    if (!config?.configured && trimmedUrl.length === 0) {
      setError(t('首次配置必须填写 HTTPS Webhook 地址。', 'An HTTPS webhook URL is required for initial setup.'));
      return;
    }
    if (trimmedUrl.length > 0 && (trimmedUrl.length > 2048 || !validateHttpsWebhookUrl(trimmedUrl))) {
      setError(
        t(
          'Webhook 地址必须是无凭据的 HTTPS 链接（不超过 2048 字符）。',
          'Webhook URL must be a valid credential-free HTTPS URL (up to 2048 characters).',
        ),
      );
      return;
    }

    setBusy('save');
    setError('');
    setNotice('');
    setTestOutcome(null);
    try {
      const saved = await request(() =>
        desktopApi.saveWebhookConfig({
          provider,
          ...(trimmedUrl.length > 0 ? { webhookUrl: trimmedUrl } : {}),
          language,
          enabled,
          minScore: scoreNum,
          dailyDigestEnabled,
        }),
      );
      if (!mounted.current) return;
      hydrate(saved);
      setWebhookUrl('');
      setNotice(
        t(
          '推送配置已保存；Webhook 密钥不会回显。',
          'Webhook configuration saved. Secret URLs are masked and never echoed back.',
        ),
      );
    } catch (err) {
      if (mounted.current) setError(message(err));
    } finally {
      if (mounted.current) setBusy('');
    }
  };

  const handleTest = async () => {
    if (busy || !config?.configured) return;
    setBusy('test');
    setError('');
    setNotice('');
    setTestOutcome(null);
    try {
      const outcome = await request(() => desktopApi.testWebhook());
      if (!mounted.current) return;
      setTestOutcome(outcome);
      if (outcome.delivered) {
        setNotice(
          t(
            `测试推送已送达 ${outcome.provider}${outcome.statusCode ? ` (HTTP ${outcome.statusCode})` : ''}。`,
            `Test alert delivered via ${outcome.provider}${outcome.statusCode ? ` (HTTP ${outcome.statusCode})` : ''}.`,
          ),
        );
      } else {
        setError(
          t(
            `测试推送未送达：${outcome.errorCode ?? 'delivery_failed'}${outcome.statusCode ? ` (HTTP ${outcome.statusCode})` : ''}`,
            `Test alert failed: ${outcome.errorCode ?? 'delivery_failed'}${outcome.statusCode ? ` (HTTP ${outcome.statusCode})` : ''}`,
          ),
        );
      }
      setReloadTick(v => v + 1);
    } catch (err) {
      if (mounted.current) setError(message(err));
    } finally {
      if (mounted.current) setBusy('');
    }
  };

  const handleDelete = async () => {
    if (busy || !config?.configured) return;
    setBusy('delete');
    setError('');
    setNotice('');
    setTestOutcome(null);
    try {
      await request(() => desktopApi.deleteWebhookConfig());
      if (!mounted.current) return;
      setConfig({
        configured: false,
        provider: null,
        maskedTarget: null,
        language: 'bilingual',
        enabled: true,
        minScore: 75,
        dailyDigestEnabled: true,
        lastSentAt: null,
        lastErrorCode: null,
      });
      setWebhookUrl('');
      setNotice(t('Webhook 推送配置已移除。', 'Webhook configuration removed.'));
    } catch (err) {
      if (mounted.current) setError(message(err));
    } finally {
      if (mounted.current) setBusy('');
    }
  };

  return (
    <section className="webhook-panel" aria-labelledby="webhook-heading">
      <div className="section-heading">
        <div>
          <h2 id="webhook-heading">{t('免费 Webhook 实时推送与每日摘要', 'Free Webhook Alerts & Daily Digest')}</h2>
          <p>
            {t(
              '支持个人微信（Server酱 / PushPlus）、企业微信、飞书、钉钉、Slack、Discord 与通用 HTTPS Webhook；仅在服务端安全存储，界面仅展示脱敏目标。',
              'Supports Personal WeChat (ServerChan / PushPlus), WeCom, Feishu, DingTalk, Slack, Discord, and Generic HTTPS webhooks. URLs are masked and never echoed back.',
            )}
          </p>
        </div>
        <button
          type="button"
          className="text-button"
          disabled={loading || busy !== ''}
          onClick={() => setReloadTick(v => v + 1)}
        >
          {t('刷新配置', 'Refresh config')}
        </button>
      </div>

      {loading ? (
        <p role="status">{t('正在载入推送配置…', 'Loading webhook configuration…')}</p>
      ) : (
        <>
          <div className="webhook-status-bar">
            {config?.configured ? (
              <>
                <span className={`opp-badge ${config.enabled ? 'opp-badge-act_now' : 'opp-badge-review'}`}>
                  {config.enabled ? t('已启用', 'Enabled') : t('已暂停', 'Paused')}
                </span>
                <span className="opp-badge">{config.provider ?? '—'}</span>
                {config.maskedTarget && <code className="opp-url-code">{config.maskedTarget}</code>}
                {config.lastSentAt && (
                  <small>
                    {t('最近发送', 'Last sent')}: {config.lastSentAt}
                  </small>
                )}
                {config.lastErrorCode && (
                  <small className="webhook-last-error">
                    {t('最近错误', 'Last error')}: {config.lastErrorCode}
                  </small>
                )}
              </>
            ) : (
              <small className="muted">
                {t('尚未配置外部 Webhook 推送渠道。', 'No external webhook channel configured yet.')}
              </small>
            )}
          </div>

          <form className="webhook-form" onSubmit={e => void handleSave(e)}>
            <div className="webhook-grid">
              <label>
                {t('推送渠道', 'Webhook provider')}
                <select
                  value={provider}
                  disabled={busy !== ''}
                  onChange={e => setProvider(e.target.value as WebhookProvider)}
                >
                  {PROVIDERS.map(item => (
                    <option key={item.value} value={item.value}>
                      {t(item.zh, item.en)}
                    </option>
                  ))}
                </select>
              </label>

              <label>
                {t('推送语言', 'Alert language')}
                <select
                  value={language}
                  disabled={busy !== ''}
                  onChange={e => setLanguage(e.target.value as PresetLanguage)}
                >
                  {LANGUAGES.map(item => (
                    <option key={item.value} value={item.value}>
                      {t(item.zh, item.en)}
                    </option>
                  ))}
                </select>
              </label>

              <label>
                {t('最低推送分 (0–100)', 'Minimum score (0–100)')}
                <input
                  type="number"
                  min="0"
                  max="100"
                  step="1"
                  required
                  disabled={busy !== ''}
                  value={minScore}
                  onChange={e => setMinScore(e.target.value)}
                />
              </label>
            </div>

            <label className="webhook-url-field">
              {config?.configured
                ? t('轮换 HTTPS Webhook 地址（留空保持当前配置）', 'Rotate HTTPS Webhook URL (leave blank to keep current)')
                : t('HTTPS Webhook 地址', 'HTTPS Webhook URL')}
              <input
                type="url"
                autoComplete="off"
                spellCheck={false}
                maxLength={2048}
                disabled={busy !== ''}
                required={!config?.configured}
                placeholder={
                  config?.configured && config.maskedTarget
                    ? t(`当前已配置 ${config.maskedTarget}，留空不变`, `Current: ${config.maskedTarget} (leave blank to keep)`)
                    : currentProviderMeta.placeholder
                }
                value={webhookUrl}
                onChange={e => setWebhookUrl(e.target.value)}
              />
              {currentProviderMeta.hintZh && (
                <small className="muted">
                  {t(currentProviderMeta.hintZh, currentProviderMeta.hintEn ?? currentProviderMeta.hintZh)}
                </small>
              )}
            </label>

            <div className="webhook-checks">
              <label className="check-field">
                <input
                  type="checkbox"
                  disabled={busy !== ''}
                  checked={enabled}
                  onChange={e => setEnabled(e.target.checked)}
                />
                <span>{t('启用高分情报 / 机会实时推送', 'Enable real-time high-score alerts')}</span>
              </label>
              <label className="check-field">
                <input
                  type="checkbox"
                  disabled={busy !== ''}
                  checked={dailyDigestEnabled}
                  onChange={e => setDailyDigestEnabled(e.target.checked)}
                />
                <span>{t('启用每日政策与机会摘要', 'Enable daily digest summary')}</span>
              </label>
            </div>

            <div className="button-row webhook-actions">
              <button type="submit" className="text-button" disabled={busy !== ''}>
                {busy === 'save' ? t('保存中…', 'Saving…') : t('保存推送配置', 'Save webhook config')}
              </button>
              <button
                type="button"
                className="text-button"
                disabled={busy !== '' || !config?.configured}
                onClick={() => void handleTest()}
              >
                {busy === 'test' ? t('发送中…', 'Sending…') : t('发送测试推送', 'Send Test Alert')}
              </button>
              <button
                type="button"
                className="text-button danger-button"
                disabled={busy !== '' || !config?.configured}
                onClick={() => void handleDelete()}
              >
                {busy === 'delete' ? t('移除中…', 'Removing…') : t('删除配置', 'Delete config')}
              </button>
            </div>
          </form>

          {notice && (
            <p className="opp-copy-status" role="status" aria-live="polite">
              {notice}
            </p>
          )}
          {testOutcome && testOutcome.delivered && (
            <p className="muted">
              {t('测试结果：已成功投递。', 'Test result: delivered successfully.')}
            </p>
          )}
          {error && (
            <div className="product-state" role="alert">
              <p>{error}</p>
            </div>
          )}
        </>
      )}
    </section>
  );
}
