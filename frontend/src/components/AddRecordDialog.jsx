import { useSettings } from '../contexts/SettingsContext';
import { useI18n } from '../i18n/I18nContext';
import { normalizeDetails, pasteDetails } from '../utils/recordDetails';
// AddRecordDialog.jsx
import { useState, useEffect, useMemo, useRef } from 'react';
import {
    Autocomplete,
    Dialog,
    DialogTitle,
    DialogContent,
    DialogActions,
    Button,
    TextField,
    MenuItem,
    Box,
    IconButton,
    Typography,
    Alert
} from '@mui/material';
import { DateTime } from 'luxon';
import { useActivities } from '../contexts/ActivityContext'
import { useRecords } from '../contexts/RecordContext';
import { getRecentMemoOptions, filterRecentMemoOptions } from '../utils/recentMemoOptions';
import ConfirmDialog from './ConfirmDialog';
import { getRecordStart, formatMinuteInput } from '../utils/recordTime';

function AddRecordDialog({
    open,
    onClose,
    onSubmit,
    activity,
    initialValue,
    initialDate,
    initialStartedAt,
    initialMemo = '',
    isEdit = false,
    onDelete,
    title,
    autoFocusMemo = false,
    submitRef
}) {
    const { t } = useI18n();
    const { isMobile } = useSettings();
    const { activities } = useActivities();
    const { records } = useRecords();
    const [selectedActivity, setSelectedActivity] = useState(activity);
    const [value, setValue] = useState('');
    const [dateValue, setDateValue] = useState(''); // count用: 記録日時
    const [startTime, setStartTime] = useState(''); // minutes用: 開始日時
    const [endTime, setEndTime] = useState('');     // minutes用: 終了日時
    const [memo, setMemo] = useState(normalizeDetails(initialMemo));
    const memoRef = useRef(null);
    const submitting = useRef(false);
    const [busy, setBusy] = useState(false);
    const [submitError, setSubmitError] = useState('');
    const [alertMessage, setAlertMessage] = useState(null);
    const alertResolver = useRef(null);
    // 標準のalertと同様に、閉じるまでは保存処理の結果を返さない。
    const showAlert = message => new Promise(resolve => {
        alertResolver.current = resolve;
        setAlertMessage(message);
    });
    const closeAlert = () => {
        setAlertMessage(null);
        alertResolver.current?.();
        alertResolver.current = null;
    };

    // activitiesを元のactivityとunitが一致するものに絞り込む
    const compatibleActivities = activities.filter(a => a.unit === activity.unit);
    const memoOptions = useMemo(
        () => getRecentMemoOptions(records, selectedActivity?.id),
        [records, selectedActivity?.id]
    );

    useEffect(() => {
        if (!activity) return;
        setSelectedActivity(activity);

        if (activity?.unit === 'count') {
            setValue(initialValue ? String(initialValue) : '');
            if (initialDate) {
                const localStr = DateTime.fromISO(initialDate, { zone: 'utc' })
                    .toLocal()
                    .toFormat("yyyy-MM-dd'T'HH:mm");
                setDateValue(localStr);
            } else {
                setDateValue(DateTime.local().toFormat("yyyy-MM-dd'T'HH:mm"));
            }
        } else if (activity?.unit === 'minutes') {
            if (initialDate) {
                // 終了時刻(ローカル)
                const endLocal = DateTime.fromISO(initialDate, { zone: 'utc' }).toLocal();
                setEndTime(formatMinuteInput(endLocal));

                // 開始時刻(=終了時刻 - duration)
                const durationMinutes = initialValue ?? 0;
                const startLocal = getRecordStart(initialDate, durationMinutes, initialStartedAt);
                setStartTime(formatMinuteInput(startLocal));
            } else {
                // 新規の場合は現在日時を設定
                const nowLocal = DateTime.local();
                setEndTime(nowLocal.toFormat("yyyy-MM-dd'T'HH:mm"));
                setStartTime(nowLocal.toFormat("yyyy-MM-dd'T'HH:mm"));
            }
        }
        setMemo(normalizeDetails(initialMemo));
    }, [activity, initialValue, initialDate, initialStartedAt, initialMemo]);

    useEffect(() => {
        if (open && autoFocusMemo && memoRef.current) {
            memoRef.current.focus();
        }
    }, [open, autoFocusMemo]);

    // 保存時処理
    const handleSubmit = async () => {
        if (submitting.current) return;
        submitting.current = true;
        setBusy(true);
        setSubmitError('');
        try {
            if (!selectedActivity) return false;
            if (selectedActivity?.unit === 'count') { // 回数により記録するもの
                const numValue = parseFloat(value);
                if (isNaN(numValue) || numValue < 0) {
                    await showAlert(t("Enter a valid count."));
                    return false;
                }
                const dtLocal = DateTime.fromFormat(dateValue, "yyyy-MM-dd'T'HH:mm");
                if (!dtLocal.isValid) {
                    await showAlert(t("Invalid date and time."));
                    return false;
                }
                const dtUtc = dtLocal.toUTC().toISO();

                const recordData = {
                    activity_id: selectedActivity.id,
                    value: numValue,
                    created_at: dtUtc,
                    memo: memo,
                };
                await onSubmit(recordData);
            } else if (selectedActivity?.unit === 'minutes') { // 分（開始時刻と終了時刻）により記録するもの
                const startLocal = DateTime.fromISO(startTime);
                const endLocal = DateTime.fromISO(endTime);

                if (!startLocal.isValid || !endLocal.isValid) {
                    await showAlert(t("Invalid start or end time."));
                    return false;
                }
                // バリデーション: 開始<=終了
                if (startLocal > endLocal) {
                    await showAlert(t("Start time must not be later than end time."));
                    return false;
                }

                const duration = endLocal.diff(startLocal, 'minutes').toObject().minutes ?? 0;
                // DBに送るのは終了時刻と経過時間（分） {value: durationInMinutes, created_at: 終了時刻(UTC)}
                const recordData = {
                    activity_id: selectedActivity.id,
                    value: duration,
                    created_at: endLocal.toUTC().toISO(),
                    memo: memo,
                };
                // 時刻を編集していなければ、保存済みのマイクロ秒と経過時間もそのまま送る。
                if (isEdit && initialDate
                    && startTime === formatMinuteInput(getRecordStart(initialDate, initialValue ?? 0))
                    && endTime === formatMinuteInput(DateTime.fromISO(initialDate, { zone: 'utc' }).toLocal())) {
                    recordData.value = initialValue ?? 0;
                    recordData.created_at = initialDate;
                }
                if (recordData.value <= 0) {
                    await showAlert(t("Duration must be greater than zero."));
                    return false;
                }
                await onSubmit(recordData);
            }
            onClose();
            return true;
        } catch (error) {
            setSubmitError(error.message || '保存に失敗しました。');
            return false;
        } finally {
            submitting.current = false;
            setBusy(false);
        }
    };

    // 終了確認からも、入力中の保存内容を同じ検証・保存処理に渡す。
    useEffect(() => {
        if (!submitRef) return;
        submitRef.current = handleSubmit;
        return () => { submitRef.current = null; };
    });

    const handleDelete = async () => {
        if (!onDelete) return;
        await onDelete();
        onClose();
    };

    const handleClose = () => {
        if (!submitting.current) onClose();
    };

    const handleKeyDown = (e) => {
        if (e.ctrlKey && e.key === 'Enter') {
            e.preventDefault();
            handleSubmit();
        }
    };

    // 時刻を ±n 分ずらす汎用関数
    const adjustTime = (timeStr, delta, setter) => {
        const dt = DateTime.fromISO(timeStr);
        if (!dt.isValid) return;
        setter(formatMinuteInput(dt.plus({ minutes: delta })));
    };

    const isValidTime = (timeStr) => (
        DateTime.fromISO(timeStr).isValid
    );

    // 回数を増減させる
    const adjustCount = (delta) => {
        setValue(prev => {
            const current = parseFloat(prev) || 0;
            const updated = Math.max(0, current + delta);
            return String(updated);
        });
    };

    // 「前のレコードの終了」を開始時刻にセット
    const fillStartWithPrevEnd = () => {
        // ① 終了時刻を基準に
        const baseline = DateTime.fromISO(endTime);

        // ② 全レコードを終了時刻(created_at)降順ソート
        const sorted = [...records].sort(
            (a, b) => new Date(b.created_at) - new Date(a.created_at)
        );

        // ③ baseline より前のレコードを探す
        const prevRec = sorted.find(rec => {
            const endLocal = DateTime.fromISO(rec.created_at, { zone: 'utc' }).toLocal();
            return endLocal.startOf('minute') < baseline;
        });

        // ④ 見つかったらその終了時刻、無ければ baseline をセット
        const dt = prevRec
            ? DateTime.fromISO(prevRec.created_at, { zone: 'utc' }).toLocal()
            : baseline;
        setStartTime(formatMinuteInput(dt));
    };

    // 「次のレコードの開始」を終了時刻にセット（無ければ今の時刻）
    const fillEndWithNextStart = () => {
        const current = DateTime.fromISO(endTime);
        // 次の記録の開始時刻は保存時刻のマイクロ秒も考慮して復元する。
        const candidates = records
            .map(r => ({ startLocal: getRecordStart(r.created_at, r.value).startOf('minute') }))
            .filter(o => o.startLocal > current)
            .sort((a, b) => a.startLocal.valueOf() - b.startLocal.valueOf());
        if (candidates.length) {
            setEndTime(formatMinuteInput(candidates[0].startLocal));
        } else {
            setEndTime(DateTime.local().toFormat("yyyy-MM-dd'T'HH:mm"));
        }
    };


    return (
        <>
        <Dialog
            fullScreen={isMobile}
            open={open}
            onClose={handleClose}
            onKeyDown={handleKeyDown}
        >
            <DialogTitle>{title && <Typography component="span" display="block">{title}</Typography>}{isEdit ? t("Edit") : t("Create")}</DialogTitle>
            <DialogContent>{submitError && <Alert severity="error">{submitError}</Alert>}
                <TextField
                    select
                    label={t("Activity")}
                    fullWidth
                    margin="dense"
                    value={selectedActivity?.id || ''}
                    onChange={(e) => {
                        const newAct = activities.find(a => a.id === Number(e.target.value));
                        if (newAct) setSelectedActivity(newAct);
                    }}
                >
                    {compatibleActivities.map((a) => (
                        <MenuItem key={a.id} value={a.id}>
                            {a.name}
                        </MenuItem>
                    ))}
                </TextField>

                {selectedActivity?.unit === 'count' && (
                    <>
                        <Box display="flex" alignItems="center" flexWrap="wrap" mb={1}>
                            <TextField
                                label={t("Count")}
                                type="number"
                                value={value}
                                onChange={(e) => setValue(e.target.value)}
                                sx={{ flex: { xs: '1 0 100%', sm: 1 }, minWidth: 0 }}
                                margin="dense"
                            />
                            <IconButton size="small" onClick={() => adjustCount(-5)}>
                                −5
                            </IconButton>
                            <IconButton size="small" onClick={() => adjustCount(-1)}>
                                −1
                            </IconButton>
                            <IconButton size="small" onClick={() => adjustCount(+1)}>
                                +1
                            </IconButton>
                            <IconButton size="small" onClick={() => adjustCount(+5)}>
                                +5
                            </IconButton>
                        </Box>
                        <TextField
                            label={t("Recorded at")}
                            type="datetime-local"
                            value={dateValue}
                            onChange={(e) => setDateValue(e.target.value)}
                            fullWidth
                            margin="dense"
                        />
                        <Autocomplete
                            freeSolo
                            options={memoOptions}
                            filterOptions={filterRecentMemoOptions}
                            inputValue={memo ?? ''}
                            onInputChange={(event, newValue) => setMemo(normalizeDetails(newValue))}
                            onChange={(event, newValue) => setMemo(normalizeDetails(newValue))}
                            forcePopupIcon={false}
                            disableClearable
                            sx={{ mt: 2 }}
                            renderInput={(params) => (
                                <TextField
                                    {...params}
                                    label={t("Details")}
                                    size="small"
                                    onPaste={(event) => pasteDetails(event, setMemo)}
                                    fullWidth
                                    inputRef={memoRef}
                                    autoFocus={autoFocusMemo}
                                />
                            )}
                        />
                    </>
                )}

                {selectedActivity?.unit === 'minutes' && (
                    <>
                        {/* 開始時刻入力＋ボタン群 */}
                        <Box mb={1.5}>
                            <Box display="flex" alignItems="center" flexWrap="wrap">
                                <TextField
                                    label={t("Start time")}
                                    type="datetime-local"
                                    value={startTime}
                                    inputProps={{ step: 60 }}
                                    onChange={(e) => setStartTime(e.target.value.slice(0, 16))}
                                    sx={{ flex: { xs: '1 0 100%', sm: 1 }, minWidth: 0 }}
                                    margin="dense"
                                />
                                <Button size="small" onClick={fillStartWithPrevEnd}>
                                    FILL
                                </Button>
                                <IconButton size="small" onClick={() => adjustTime(startTime, -5, setStartTime)}>
                                    −5
                                </IconButton>
                                <IconButton size="small" onClick={() => adjustTime(startTime, -1, setStartTime)}>
                                    −1
                                </IconButton>
                                <IconButton size="small" onClick={() => adjustTime(startTime, +1, setStartTime)}>
                                    +1
                                </IconButton>
                                <IconButton size="small" onClick={() => adjustTime(startTime, +5, setStartTime)}>
                                    +5
                                </IconButton>
                            </Box>
                            {!isEdit && (
                                <Box
                                    display="flex"
                                    alignItems="center"
                                    flexWrap="wrap"
                                    gap={0.75}
                                    mt={0.5}
                                >
                                    <Typography variant="caption" color="text.secondary" sx={{ mr: 0.25 }}>
                                        {t("From end time")}
                                    </Typography>
                                    {[15, 30, 60].map((minutes) => (
                                        <Button
                                            key={minutes}
                                            size="small"
                                            variant="outlined"
                                            disabled={!isValidTime(endTime)}
                                            aria-label={t("Set start to {count} minutes before end", { count: minutes })}
                                            onClick={() => adjustTime(endTime, -minutes, setStartTime)}
                                            sx={{ minWidth: 0, px: 1.25 }}
                                        >
                                            {t("{count} minutes before", { count: minutes })}
                                        </Button>
                                    ))}
                                </Box>
                            )}
                        </Box>

                        {/* 終了時刻入力＋ボタン群 */}
                        <Box mb={1}>
                            <Box display="flex" alignItems="center" flexWrap="wrap">
                                <TextField
                                    label={t("End time")}
                                    type="datetime-local"
                                    value={endTime}
                                    inputProps={{ step: 60 }}
                                    onChange={(e) => setEndTime(e.target.value.slice(0, 16))}
                                    sx={{ flex: { xs: '1 0 100%', sm: 1 }, minWidth: 0 }}
                                    margin="dense"
                                />
                                <Button size="small" onClick={fillEndWithNextStart}>
                                    FILL
                                </Button>
                                <IconButton size="small" onClick={() => adjustTime(endTime, -5, setEndTime)}>
                                    −5
                                </IconButton>
                                <IconButton size="small" onClick={() => adjustTime(endTime, -1, setEndTime)}>
                                    −1
                                </IconButton>
                                <IconButton size="small" onClick={() => adjustTime(endTime, +1, setEndTime)}>
                                    +1
                                </IconButton>
                                <IconButton size="small" onClick={() => adjustTime(endTime, +5, setEndTime)}>
                                    +5
                                </IconButton>
                            </Box>
                            {!isEdit && (
                                <Box
                                    display="flex"
                                    alignItems="center"
                                    flexWrap="wrap"
                                    gap={0.75}
                                    mt={0.5}
                                >
                                    <Typography variant="caption" color="text.secondary" sx={{ mr: 0.25 }}>
                                        {t("From start time")}
                                    </Typography>
                                    {[15, 30, 60].map((minutes) => (
                                        <Button
                                            key={minutes}
                                            size="small"
                                            variant="outlined"
                                            disabled={!isValidTime(startTime)}
                                            aria-label={t("Set end to {count} minutes after start", { count: minutes })}
                                            onClick={() => adjustTime(startTime, minutes, setEndTime)}
                                            sx={{ minWidth: 0, px: 1.25 }}
                                        >
                                            {t("{count} minutes after", { count: minutes })}
                                        </Button>
                                    ))}
                                </Box>
                            )}
                        </Box>

                        <Autocomplete
                            freeSolo
                            options={memoOptions}
                            filterOptions={filterRecentMemoOptions}
                            inputValue={memo ?? ''}
                            onInputChange={(event, newValue) => setMemo(normalizeDetails(newValue))}
                            onChange={(event, newValue) => setMemo(normalizeDetails(newValue))}
                            forcePopupIcon={false}
                            disableClearable
                            sx={{ mt: 2 }}
                            renderInput={(params) => (
                                <TextField
                                    {...params}
                                    label={t("Details")}
                                    size="small"
                                    onPaste={(event) => pasteDetails(event, setMemo)}
                                    fullWidth
                                    inputRef={memoRef}
                                    autoFocus={autoFocusMemo}
                                />
                            )}
                        />
                    </>
                )}
            </DialogContent>
            <DialogActions>
                {isEdit && onDelete && (
                    <Button onClick={handleDelete} color="error" sx={{ mr: 'auto' }}>
                        {t("Delete")}
                    </Button>
                )}
                <Button disabled={busy} onClick={handleClose}>{t("Cancel")}</Button>
                <Button disabled={busy} onClick={handleSubmit} variant="contained" color="primary">
                    {t("Submit")}
                </Button>
            </DialogActions>
        </Dialog>
        <ConfirmDialog open={alertMessage !== null} content={alertMessage}
            confirmLabel="OK" onConfirm={closeAlert} />
        </>
    );
}

export default AddRecordDialog;
