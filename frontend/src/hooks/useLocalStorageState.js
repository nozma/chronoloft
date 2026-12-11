import { useState, useEffect, useRef, useCallback } from 'react';
import { isMenuBarPanel } from '../utils/desktop';
import { mirrorExclusions } from '../services/settings';

function normalizeExclusionIds(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
  const result = Object.create(null);
  for (const [id, excluded] of Object.entries(value)) {
    // 不正な値はそのまま検証に渡し、有効なIDだけを文字列のまま揃える。
    if (!/^[0-9]{1,19}$/.test(id) || typeof excluded !== 'boolean') return value;
    const canonical = id.replace(/^0+(?=[0-9])/, '');
    result[canonical] = Boolean(result[canonical]) || excluded;
  }
  return result;
}

/**
 * 指定したキーのローカルストレージの値を状態として管理するカスタムフック
 * @param {string} key - ローカルストレージのキー
 * @param {*} defaultValue - 初期値
 * @returns {[any, Function]} - 現在の状態と状態を更新する関数
 */
function useLocalStorageState(key, defaultValue) {
  const isExclusion = key === 'groupExclusions' || key === 'activityExclusions';
  // パネルでの再読み込みは表示専用。除外設定の保存は通常画面で行う。
  const panelExclusion = isExclusion && isMenuBarPanel();
  const readFailure = useRef(null);
  const [state, setState] = useState(() => {
    try {
      const stored = localStorage.getItem(key);
      const value = stored !== null ? JSON.parse(stored) : defaultValue;
      return isExclusion ? normalizeExclusionIds(value) : value;
    } catch (error) {
      if (isExclusion) readFailure.current = error;
      console.error(`Error parsing localStorage key "${key}":`, error);
      return defaultValue;
    }
  });

  const stateRef = useRef(state);
  stateRef.current = state;
  const saveQueue = useRef(Promise.resolve());

  useEffect(() => {
    if (panelExclusion || (isExclusion && readFailure.current)) return;
    try {
      if (state === undefined) {
        localStorage.removeItem(key);
      } else {
        localStorage.setItem(key, JSON.stringify(state));
      }
    } catch (error) {
      console.error(`Error setting localStorage key "${key}":`, error);
    }
  }, [key, state, isExclusion, panelExclusion]);

  useEffect(() => {
    // 初回の取り込みだけに限定し、操作後に古い除外を再追加しない。
    if (isExclusion && !panelExclusion && !readFailure.current) {
      mirrorExclusions(key, stateRef.current, true)
        .catch(error => console.error('集計除外設定を反映できませんでした。', error));
    }
  }, [key, isExclusion, panelExclusion]);

  const setExclusion = useCallback((update) => {
    // 反映に失敗した変更を画面上だけで保存済みにしない。
    const operation = saveQueue.current.catch(() => {}).then(async () => {
      if (readFailure.current) throw readFailure.current;
      const next = typeof update === 'function' ? update(stateRef.current) : update;
      await mirrorExclusions(key, next, false, stateRef.current);
      stateRef.current = next;
      setState(next);
    });
    saveQueue.current = operation;
    operation.catch(error => console.error('集計除外設定を反映できませんでした。', error));
    return operation;
  }, [key]);

  return [state, isExclusion && !panelExclusion ? setExclusion : setState];
}

export default useLocalStorageState;
