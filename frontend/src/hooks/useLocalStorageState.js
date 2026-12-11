import { useState, useEffect, useRef, useCallback } from 'react';
import { mirrorExclusions } from '../services/settings';

/**
 * 指定したキーのローカルストレージの値を状態として管理するカスタムフック
 * @param {string} key - ローカルストレージのキー
 * @param {*} defaultValue - 初期値
 * @returns {[any, Function]} - 現在の状態と状態を更新する関数
 */
function useLocalStorageState(key, defaultValue) {
  const [state, setState] = useState(() => {
    try {
      const stored = localStorage.getItem(key);
      return stored !== null ? JSON.parse(stored) : defaultValue;
    } catch (error) {
      console.error(`Error parsing localStorage key "${key}":`, error);
      return defaultValue;
    }
  });

  const stateRef = useRef(state);
  stateRef.current = state;
  const saveQueue = useRef(Promise.resolve());
  const isExclusion = key === 'groupExclusions' || key === 'activityExclusions';

  useEffect(() => {
    try {
      if (state === undefined) {
        localStorage.removeItem(key);
      } else {
        localStorage.setItem(key, JSON.stringify(state));
        if (key === 'groupExclusions' || key === 'activityExclusions') {
          mirrorExclusions(key, state, true).catch(error => console.error('集計除外設定を反映できませんでした。', error));
        }
      }
    } catch (error) {
      console.error(`Error setting localStorage key "${key}":`, error);
    }
  }, [key, state]);

  const setExclusion = useCallback((update) => {
    // 反映に失敗した変更を画面上だけで保存済みにしない。
    const operation = saveQueue.current.catch(() => {}).then(async () => {
      const next = typeof update === 'function' ? update(stateRef.current) : update;
      await mirrorExclusions(key, next);
      stateRef.current = next;
      setState(next);
    });
    saveQueue.current = operation;
    operation.catch(error => console.error('集計除外設定を反映できませんでした。', error));
    return operation;
  }, [key]);

  return [state, isExclusion ? setExclusion : setState];
}

export default useLocalStorageState;
