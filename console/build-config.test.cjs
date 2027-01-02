const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');

async function withNodeEnv(value, run) {
    const previous = process.env.NODE_ENV;
    process.env.NODE_ENV = value;
    try {
        return await run();
    } finally {
        if (previous === undefined) delete process.env.NODE_ENV;
        else process.env.NODE_ENV = previous;
    }
}

async function config(command) {
    const { resolveConfig } = await import('vite');
    return withNodeEnv(command === 'serve' ? 'development' : 'production', () =>
        resolveConfig({ configFile: join(__dirname, 'vite.config.ts') }, command));
}

test('the production build keeps the previous browser target and excludes Vue devtools', async () => {
    const resolved = await config('build');
    assert.deepEqual(resolved.build.target, ['es2020', 'edge88', 'firefox78', 'chrome87', 'safari14']);
    assert.ok(!resolved.plugins.some((plugin) => /devtools|inspector/.test(plugin.name)));
    assert.ok(resolved.plugins.some((plugin) => plugin.name === 'vite:vue'));
});

test('the local development server retains both management proxy endpoints', async () => {
    const resolved = await config('serve');
    assert.equal(resolved.server.host, '127.0.0.1');
    assert.equal(resolved.server.proxy['/core.whm'].target, 'http://127.0.0.1:3311/');
    assert.equal(resolved.server.proxy['/csrf_token'].target, 'http://127.0.0.1:3311/');
    assert.ok(resolved.plugins.some((plugin) => /devtools/.test(plugin.name)));
});

test('the production module graph is self-contained and contains no development tooling', async () => {
    const { build } = await import('vite');
    const result = await withNodeEnv('production', () => build({
        configFile: join(__dirname, 'vite.config.ts'),
        build: { write: false },
        logLevel: 'silent',
    }));
    const outputs = Array.isArray(result) ? result : [result];
    for (const { output } of outputs) {
        const files = new Set(output.map((item) => item.fileName));
        const chunks = output.filter((item) => item.type === 'chunk');
        assert.ok(chunks.length > 1, 'the console must retain its lazy-loaded routes');
        assert.ok(files.has('index.html'));
        for (const chunk of chunks) {
            for (const dependency of [...chunk.imports, ...chunk.dynamicImports]) {
                assert.ok(files.has(dependency), `${chunk.fileName}: unresolved ${dependency}`);
            }
            for (const id of Object.keys(chunk.modules)) {
                assert.doesNotMatch(
                    id,
                    /vite-plugin-vue-(devtools|inspector)|@vue\/devtools-(core|kit|shared)|@vitejs\/devtools|vitest|\.test\.[cm]?[jt]s/,
                    id,
                );
            }
            assert.ok(!/\/@vite\/client|__VUE_DEVTOOLS_GLOBAL_HOOK__/.test(chunk.code), chunk.fileName);
        }
    }
});

test('the lock matches the manifest and resolves registry packages with integrity checks', () => {
    const manifest = JSON.parse(readFileSync(join(__dirname, 'package.json'), 'utf8'));
    const lock = JSON.parse(readFileSync(join(__dirname, 'package-lock.json'), 'utf8'));
    assert.equal(lock.lockfileVersion, 3);
    assert.equal(manifest.scripts.build, 'run-p type-check "build-only -- {@}" --');
    for (const field of ['dependencies', 'devDependencies', 'engines']) {
        assert.deepEqual(lock.packages[''][field], manifest[field]);
    }
    for (const [name, entry] of Object.entries(lock.packages)) {
        if (!name) continue;
        assert.equal(new URL(entry.resolved).origin, 'https://registry.npmjs.org', name);
        assert.match(entry.integrity, /^sha512-/, name);
    }
});
