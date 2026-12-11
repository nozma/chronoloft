import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../useLocalStorageState.js', import.meta.url), 'utf8')
    .replace(/^import .*;\n/gm, '').replace('export default useLocalStorageState;', '');

function harness(key, runEffects = false, corruptCache = false, panel = false, saved = '{"1":true}') {
    let value;
    let initialized = false;
    let index = 0;
    const refs = [];
    const effects = [];
    let effectIndex = 0;
    const calls = [];
    const writes = [];
    let save = async () => {};
    const context = vm.createContext({
        Promise, isMenuBarPanel: () => panel, console: { error() {} },
        localStorage: { getItem: () => corruptCache ? '{broken' : saved, setItem: (...args) => writes.push(args) },
        useState: init => {
            if (!initialized) { value = init(); initialized = true; }
            return [value, next => { value = typeof next === 'function' ? next(value) : next; }];
        },
        useRef: initial => refs[index++] ||= { current: initial },
        useEffect: (fn, deps) => {
            const i = effectIndex++;
            if (runEffects && (!effects[i] || deps.some((value, j) => value !== effects[i][j]))) fn();
            effects[i] = deps;
        },
        useCallback: fn => fn,
        mirrorExclusions: async (...args) => { calls.push(args); await save(); },
    });
    vm.runInContext(source + '\nthis.hook = useLocalStorageState;', context);
    return {
        render: () => { index = 0; effectIndex = 0; return context.hook(key, {}); },
        get value() { return JSON.parse(JSON.stringify(value)); }, calls, writes,
        set save(fn) { save = fn; },
    };
}

test('起動端末へ反映してから画面の集計除外を更新し、連続操作を順に保存する', async () => {
    const h = harness('activityExclusions');
    const [, set] = h.render();
    let release;
    h.save = () => new Promise(resolve => { release = resolve; });
    const first = set(prev => ({ ...prev, 2: true }));
    await Promise.resolve();
    await Promise.resolve();
    assert.deepEqual(h.value, { 1: true });
    release();
    await first;
    assert.deepEqual(h.value, { 1: true, 2: true });
    h.save = async () => {};
    await Promise.all([set(prev => ({ ...prev, 3: true })), set(prev => ({ ...prev, 4: true }))]);
    assert.deepEqual(h.value, { 1: true, 2: true, 3: true, 4: true });
});

test('反映に失敗した除外変更は保存済みにせず、通常のローカル保存には通信を加えない', async () => {
    const h = harness('groupExclusions');
    const [, set] = h.render();
    h.save = async () => { throw new Error('offline'); };
    await assert.rejects(set({ 2: true }));
    assert.deepEqual(h.value, { 1: true });
    const normal = harness('chart.mode');
    normal.render()[1]('time');
    assert.equal(normal.value, 'time');
    assert.equal(normal.calls.length, 0);
});


test('初回取り込みを操作後に再送せず、変更したIDだけを保存する', async () => {
    const h = harness('activityExclusions', true);
    const [, set] = h.render();
    await Promise.resolve();
    assert.equal(h.calls.length, 1);
    assert.equal(h.calls[0][2], true);
    await set(prev => ({ ...prev, 2: true }));
    h.render();
    assert.equal(h.calls.length, 2);
    assert.equal(h.calls[1][2], false);
    assert.deepEqual(JSON.parse(JSON.stringify(h.calls[1][3])), { 1: true });
});


test('除外キャッシュを読めないときは空の設定を取り込まず、上書きもしない', async () => {
    const h = harness('activityExclusions', true, true);
    const [, set] = h.render();
    await Promise.resolve();
    assert.equal(h.calls.length, 0);
    await assert.rejects(set({ 2: true }));
    assert.equal(h.calls.length, 0);
    assert.equal(h.writes.length, 0);
});


test('メニューバーパネルの初回表示と再表示は除外設定を書き戻さない', async () => {
    for (const key of ['groupExclusions', 'activityExclusions']) {
        const h = harness(key, true, false, true);
        const [, refresh] = h.render();
        await refresh({});
        h.render();
        assert.deepEqual(h.value, {});
        assert.equal(h.calls.length, 0);
        assert.equal(h.writes.length, 0);
    }
});

test('旧形式のIDを含む除外設定も画面で解除し、同じIDで変更を送る', async () => {
    for (const key of ['activityExclusions', 'groupExclusions']) {
        const h = harness(key, true, false, false, '{"01":true,"1":false,"9007199254740993":true}');
        const [, set] = h.render();
        assert.deepEqual(h.value, { 1: true, '9007199254740993': true });
        await set(previous => {
            const next = { ...previous };
            delete next['1'];
            return next;
        });
        assert.deepEqual(h.value, { '9007199254740993': true });
        const [, next, initial, previous] = h.calls.at(-1);
        assert.equal(initial, false);
        assert.equal(previous['1'], true);
        assert.equal(next['1'], undefined);
        assert.equal(next['01'], undefined);
    }
});
