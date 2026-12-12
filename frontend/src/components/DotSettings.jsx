import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react';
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
    if (!response.ok) throw new Error(data.error || '外部AI連携の設定を取得できませんでした。');
    return data;
}

export default forwardRef(function DotSettings({ disabled }, ref) {
    const { t } = useI18n();
    const [saved, setSaved] = useState(null);
    const [enabled, setEnabled] = useState(false);
    const [error, setError] = useState('');
    const draft = useRef({ edited: false, dirty: false });
    useEffect(() => {
        let cancelled = false;
        request().then(data => {
            if (cancelled) return;
            setSaved(data.enabled);
            if (!draft.current.edited) setEnabled(data.enabled);
        }).catch(reason => { if (!cancelled) setError(reason.message); });
        return () => { cancelled = true; };
    }, []);
    useImperativeHandle(ref, () => ({
        reset: () => { draft.current = { edited: true, dirty: true }; setEnabled(false); },
        save: async () => {
            if (!draft.current.dirty) return;
            const data = await request('PATCH', enabled);
            setSaved(data.enabled);
            setError('');
            draft.current.dirty = false;
        },
    }));
    return <Stack spacing={1}>
        <FormControlLabel label={t('Allow external AI integration on this Mac')}
            control={<Switch checked={enabled} disabled={disabled || saved === null}
                onChange={event => { draft.current = { edited: true, dirty: true }; setEnabled(event.target.checked); }} />} />
        {error && <Alert severity="error">{error}</Alert>}
    </Stack>;
});
