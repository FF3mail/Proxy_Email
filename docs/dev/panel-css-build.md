# Rebuilding `web/assets/panel-tailwind.css`

Panel pages use a prebuilt Tailwind CSS v3 bundle (NFR-17). Rebuild when Tailwind class names change under `web/`.

## Tooling

Download the **standalone** Tailwind CSS CLI at build time only (do not commit the binary):

- Project: [tailwindlabs/tailwindcss](https://github.com/tailwindlabs/tailwindcss)
- Version used for the committed file: **3.4.19**
- Asset: `tailwindcss-linux-x64` from release `v3.4.19`

```bash
TW_VERSION=3.4.19
curl -sL -o tailwindcss \
  "https://github.com/tailwindlabs/tailwindcss/releases/download/v${TW_VERSION}/tailwindcss-linux-x64"
chmod +x tailwindcss
```

## Input files (create in a temporary directory)

`input.css`:

```css
@tailwind base;
@tailwind components;
@tailwind utilities;
```

`tailwind.config.js` (paths relative to the checkout top level):

```js
/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./web/**/*.php",
    "./web/assets/*.js",
  ],
  theme: {
    extend: {},
  },
  plugins: [],
};
```

## Build command

From the checkout top level, with `tailwindcss` and `input.css` in the current directory:

```bash
./tailwindcss \
  -i input.css \
  -c tailwind.config.js \
  -o web/assets/panel-tailwind.css \
  --minify
```

No `safelist` entries are required when content globs cover all PHP/JS that emit Tailwind classes (including classes built via PHP string concatenation, as long as the literal tokens remain in source).

Commit only `web/assets/panel-tailwind.css`; do not commit `tailwindcss`, `node_modules`, or npm lockfiles.