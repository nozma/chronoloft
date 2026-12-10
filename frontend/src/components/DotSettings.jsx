import { forwardRef, useEffect, useImperativeHandle, useState } from 'react';
import { Alert, FormControlLabel, Stack, Switch } from '@mui/material';
import { useI18n } from '../i18n/I18nContext';

async function request(method = 'GET', enabled) {
    const response = await fetch('/api/settings/dot', {
        method,
        signal: AbortSignal.timeout(10000),
        headers: { 'Content-Type': 'application/json', 'X-Chronoloft': '1' },
        ...(method === 'PATCH' ? { body: JSON.stringify({ enabled }) } : {}),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Dot連携の設定を取得できませんでした。');
    return data;
}

export default forwardRef(function DotSettings({ disabled }, ref) {
    const { t } = useI18n();
    const [saved, setSaved] = useState(null);
    const [enabled, setEnabled] = useState(false);
    const [error, setError] = useState('');
    useEffect(() => {
        let cancelled = false;
        request().then(data => {
            if (cancelled) return;
            setSaved(data.enabled);
            setEnabled(data.enabled);
        }).catch(reason => { if (!cancelled) setError(reason.message); });
        return () => { cancelled = true; };
    }, []);
    useImperativeHandle(ref, () => ({
        reset: () => setEnabled(false),
        save: async () => {
            if (saved === null) throw new Error(error || 'Dot連携の設定の取得をお待ちください。');
            if (saved !== enabled) {
                const data = await request('PATCH', enabled);
                setSaved(data.enabled);
            }
        },
    }));
    return <Stack spacing={1}>
        <FormControlLabel label={t('Allow Dot integration on this Mac')}
            control={<Switch checked={enabled} disabled={disabled || saved === null}
                onChange={event => setEnabled(event.target.checked)} />} />
        {error && <Alert severity="error">{error}</Alert>}
    </Stack>;
});
