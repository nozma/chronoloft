import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { transformSync } from 'esbuild';

const source = transformSync(readFileSync(new URL('../../components/DotSettings.jsx', import.meta.url), 'utf8'), {
    loader: 'jsx', jsx: 'automatic', format: 'cjs',
}).code;

async function settings(initial = false, failSave = false, deferRead = false, failRead = false) {
    const values = [];
    let index = 0;
    let mounted = false;
    let effect;
    let tree;
    const ref = {};
    const requests = [];
    let releaseRead;
    const pendingRead = new Promise(resolve => { releaseRead = resolve; });
    const jsx = (type, props) => ({ type, props });
    const modules = {
        react: {
            forwardRef: component => component,
            useState: initialValue => {
                const slot = index++;
                if (!(slot in values)) values[slot] = initialValue;
                return [values[slot], value => { values[slot] = value; }];
            },
            useEffect: callback => { if (!mounted) effect = callback; },
            useRef: initialValue => {
                const slot = index++;
                return values[slot] ??= { current: initialValue };
            },
            useImperativeHandle: (target, callback) => { target.current = callback(); },
        },
        '@mui/material': new Proxy({}, { get: (_, name) => name }),
        '../i18n/I18nContext': { useI18n: () => ({ t: key => key }) },
        'react/jsx-runtime': { jsx, jsxs: jsx },
    };
    const context = vm.createContext({
        module: { exports: {} }, AbortSignal,
        require: name => { assert.ok(name in modules, name); return modules[name]; },
        fetch: async (_, options) => {
            requests.push(options);
            if (deferRead && options.method === 'GET') await pendingRead;
            if (failRead && options.method === 'GET') return { ok: false, json: async () => ({ error: '取得失敗' }) };
            if (options.method === 'PATCH' && failSave) return { ok: false, json: async () => ({ error: '保存失敗' }) };
            return { ok: true, json: async () => ({ enabled: options.method === 'PATCH' ? JSON.parse(options.body).enabled : initial }) };
        },
    });
    vm.runInContext(source, context);
    function render() {
        index = 0;
        tree = context.module.exports.default({ disabled: false }, ref);
    }
    render();
    effect();
    mounted = true;
    await new Promise(resolve => setImmediate(resolve));
    render();
    return {
        requests, ref,
        async finishRead() { releaseRead(); await new Promise(resolve => setImmediate(resolve)); render(); },
        reset() { ref.current.reset(); render(); },
        get control() { return tree.props.children[0].props.control.props; },
        change(enabled) { this.control.onChange({ target: { checked: enabled } }); render(); },
        async save() { await ref.current.save(); render(); },
    };
}

test('Dotの許可は適用時だけ保存し、再表示でサーバーの許可を復元する', async () => {
    const ui = await settings();
    assert.equal(ui.control.checked, false);
    ui.change(true);
    assert.equal(ui.requests.length, 1);
    await ui.save();
    assert.deepEqual(JSON.parse(ui.requests[1].body), { enabled: true });
    await ui.save();
    assert.equal(ui.requests.length, 2);
    const reopened = await settings(true);
    assert.equal(reopened.control.checked, true);
    reopened.change(false);
    await reopened.save();
    assert.deepEqual(JSON.parse(reopened.requests[1].body), { enabled: false });
});

test('Dotの設定保存に失敗したら成功扱いにせず、再適用できる', async () => {
    const ui = await settings(false, true);
    ui.change(true);
    await assert.rejects(ui.save(), /保存失敗/);
    await assert.rejects(ui.save(), /保存失敗/);
    assert.equal(ui.requests.filter(request => request.method === 'PATCH').length, 2);
});

test('取得中にリセットしたDot許可を、遅れて届いたオンで戻さない', async () => {
    const ui = await settings(true, false, true);
    ui.reset();
    await ui.finishRead();
    assert.equal(ui.control.checked, false);
    await ui.save();
    assert.deepEqual(JSON.parse(ui.requests[1].body), { enabled: false });
});

test('Dotの設定取得に失敗しても他の設定の適用を妨げず、リセットではオフを保存できる', async () => {
    const ui = await settings(false, false, false, true);
    await ui.save();
    assert.equal(ui.requests.length, 1);
    ui.reset();
    await ui.save();
    assert.deepEqual(JSON.parse(ui.requests[1].body), { enabled: false });
});

test('Dot許可のリセットは、画面を開いたときもオフだった場合でもサーバーに送る', async () => {
    const ui = await settings(false);
    ui.reset();
    await ui.save();
    assert.deepEqual(JSON.parse(ui.requests[1].body), { enabled: false });
});
