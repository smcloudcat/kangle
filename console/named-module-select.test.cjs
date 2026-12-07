const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { test } = require('node:test');
const { parse, compileScript } = require('@vue/compiler-sfc');
const ts = require('typescript');
const vue = require('vue');

// Compile the real SFC, then mount it with Vue's renderer without a browser DOM.
const source = readFileSync(`${__dirname}/src/views/acccess/NamedModuleSelectView.vue`, 'utf8');
const { descriptor } = parse(source);
const compiled = compileScript(descriptor, { id: 'named-module-select-test', inlineTemplate: true });
const code = ts.transpileModule(compiled.content, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

function mount(props, whmGet) {
    const module = { exports: {} };
    new Function('require', 'module', 'exports', code)((name) => {
        if (name === '@/components/Whm.vue') return { whm_get: whmGet };
        return require(name);
    }, module, module.exports);
    const node = (type, text = '') => ({ type, text, props: {}, children: [] });
    const renderer = vue.createRenderer({
        createElement: node,
        createText: (text) => node('#text', text),
        createComment: (text) => node('#comment', text),
        setText: (el, text) => { el.text = text; },
        setElementText: (el, text) => { el.text = text; el.children = []; },
        patchProp: (el, key, previous, value) => { el.props[key] = value; },
        insert(el, parent, anchor = null) {
            if (el.parent) this.remove(el);
            const index = parent.children.indexOf(anchor);
            parent.children.splice(index < 0 ? parent.children.length : index, 0, el);
            el.parent = parent;
        },
        remove(el) {
            const index = el.parent?.children.indexOf(el) ?? -1;
            if (index >= 0) el.parent.children.splice(index, 1);
        },
        parentNode: (el) => el.parent,
        nextSibling: (el) => el.parent?.children[el.parent.children.indexOf(el) + 1] ?? null,
    });
    const state = vue.reactive(props);
    const selected = [];
    const app = renderer.createApp({
        render: () => vue.h(module.exports.default, {
            ...state, onSelect_module: (value) => selected.push(value),
        }),
    });
    const root = node('root');
    app.mount(root);
    function find(type, el = root) {
        if (el.type === type) return el;
        return el.children.map((child) => find(type, child)).find(Boolean);
    }
    return { app, state, selected, find };
}
test('WHM script-only SFC exports a component and keeps its request helpers', async () => {
    const { descriptor } = parse(readFileSync(`${__dirname}/src/components/Whm.vue`, 'utf8'));
    const script = compileScript(descriptor, { id: 'whm-test' });
    const output = ts.transpileModule(script.content, {
        compilerOptions: { module: ts.ModuleKind.CommonJS },
    }).outputText;
    const module = { exports: {} };
    const calls = [];
    new Function('module', 'exports', 'fetch', output)(module, module.exports, async (...args) => {
        calls.push(args);
        return { json: async () => ({ result: 'ok' }) };
    });
    assert.ok(module.exports.default, 'Vite requires a default component export for a .vue import');
    assert.deepEqual(await module.exports.whm_get('list_module', { access: 'request' }), { result: 'ok' });
    assert.equal(calls[0][0], '/core.whm?access=request&whm_call=list_module&format=json');
    await module.exports.whm_post('edit_chain', { name: 'a b' });
    assert.equal(calls[1][1].method, 'POST');
    assert.equal(calls[1][1].body.toString(), 'name=a+b');
});

const settle = () => new Promise((resolve) => setImmediate(resolve));

test('ACL selection uses the API module name, emits the reference and resets the dropdown', async () => {
    const calls = [];
    const entry = { name: 'trusted', module: 'ip' };
    const view = mount({ access: 'request', type: 0 }, async (...args) => {
        calls.push(args);
        return { result: { acl: [entry], mark: [{ name: 'wrong', module: 'header' }] } };
    });
    await settle();
    assert.deepEqual(calls, [['list_available_named_module', { access: 'request', type: 0 }]]);
    const select = view.find('select');
    assert.deepEqual(select.children.filter((el) => el.type === 'option').map((el) => el.props.value), ['', 'trusted']);
    const target = { value: 'trusted' };
    select.props.onChange({ target });
    assert.deepEqual(view.selected, [entry]);
    assert.equal(target.value, '');
    select.props.onChange({ target: { value: '' } });
    select.props.onChange({ target: { value: 'missing' } });
    assert.equal(view.selected.length, 1);
    view.app.unmount();
});

test('mark selection passes virtual-host scope and tolerates absent arrays', async () => {
    const calls = [];
    const view = mount({ access: 'response', type: 1, vh: 'example.test' }, async (...args) => {
        calls.push(args);
        return { result: { mark: [{ name: 'tag', module: 'header' }] } };
    });
    await settle();
    assert.deepEqual(calls[0][1], { access: 'response', type: 1, vh: 'example.test' });
    view.find('select').props.onChange({ target: { value: 'tag' } });
    assert.deepEqual(view.selected, [{ name: 'tag', module: 'header' }]);
    view.app.unmount();
    const empty = mount({ access: 'request', type: 0 }, async () => ({ result: {} }));
    await settle();
    assert.equal(empty.find('select').children.filter((el) => el.type === 'option').length, 1);
    empty.app.unmount();
});

test('mounted and watched request failures stay empty and allow a subsequent retry', async () => {
    let calls = 0;
    const view = mount({ access: 'request', type: 0 }, async () => {
        calls += 1;
        if (calls < 3) throw new Error('network unavailable');
        return { result: { mark: [{ name: 'recovered', module: 'header' }] } };
    });
    const options = () => view.find('select').children.filter((el) => el.type === 'option').map((el) => el.props.value);
    await settle();
    assert.equal(calls, 1);
    assert.deepEqual(options(), ['']);
    view.state.vh = 'retry.test';
    await settle();
    assert.equal(calls, 2);
    assert.deepEqual(options(), ['']);
    view.state.type = 1;
    await settle();
    assert.equal(calls, 3);
    assert.deepEqual(options(), ['', 'recovered']);
    view.find('select').props.onChange({ target: { value: 'recovered' } });
    assert.deepEqual(view.selected, [{ name: 'recovered', module: 'header' }]);
    view.app.unmount();
});

test('an older rejected request cannot erase the successful current scope', async () => {
    const pending = [];
    const view = mount({ access: 'request', type: 0 }, () => new Promise((resolve, reject) => pending.push({ resolve, reject })));
    view.state.vh = 'current.test';
    await vue.nextTick();
    pending[1].resolve({ result: { acl: [{ name: 'current', module: 'ip' }] } });
    await settle();
    pending[0].reject(new Error('old request failed'));
    await settle();
    const options = view.find('select').children.filter((el) => el.type === 'option').map((el) => el.props.value);
    assert.deepEqual(options, ['', 'current']);
    view.app.unmount();
});

test('scope changes reload options and discard an older in-flight response', async () => {
    const pending = [];
    const view = mount({ access: 'request', type: 0 }, (...args) => new Promise((resolve) => pending.push({ args, resolve })));
    view.state.type = 1;
    view.state.vh = 'other.test';
    await vue.nextTick();
    assert.equal(pending.length, 2);
    pending[1].resolve({ result: { mark: [{ name: 'new', module: 'header' }] } });
    await settle();
    pending[0].resolve({ result: { acl: [{ name: 'old', module: 'ip' }] } });
    await settle();
    const select = view.find('select');
    assert.deepEqual(select.children.filter((el) => el.type === 'option').map((el) => el.props.value), ['', 'new']);
    assert.deepEqual(pending[1].args[1], { access: 'request', type: 1, vh: 'other.test' });
    view.app.unmount();
});
