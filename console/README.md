# console

kangle web console

## Recommended IDE Setup

[VSCode](https://code.visualstudio.com/) + [Volar](https://marketplace.visualstudio.com/items?itemName=Vue.volar) (and disable Vetur).

## Type Support for `.vue` Imports in TS

TypeScript cannot handle type information for `.vue` imports by default, so we replace the `tsc` CLI with `vue-tsc` for type checking. In editors, we need [Volar](https://marketplace.visualstudio.com/items?itemName=Vue.volar) to make the TypeScript language service aware of `.vue` types.

## Customize configuration

See [Vite Configuration Reference](https://vite.dev/config/).

## Project Setup

Use Node.js 22.12+, 24.x or 26+, with npm 10 or newer. The lockfile is
installed from the official npm registry; unsupported Node versions are rejected.

```sh
npm ci
npm audit --package-lock-only --ignore-scripts --audit-level=low
npm test
```

### Compile and Hot-Reload for Development

```sh
npm run dev
```

### Type-Check, Compile and Minify for Production

```sh
npm run build
# Optional isolated output, including paths containing spaces:
npm run build -- --outDir "../build/console"
```

Builds go to `dist/`, not the native `webadmin/` source directory. Vue DevTools
is enabled only for the loopback development server. The production JavaScript
target retains the Vite 6 browser floor; this is not a polyfill or a claim of
testing every browser version.

CI audits development and runtime dependencies, checks types and components,
then retains the production files and a CycloneDX frontend dependency inventory.
The inventory describes npm packages, not the native server's linked libraries.

