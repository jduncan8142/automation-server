# Vendored third-party assets

Nothing here is loaded from a CDN at runtime; every file is served from `/static/vendor/`.

## htmx

| | |
|---|---|
| File | `htmx-2.0.11.min.js` (byte-identical to `package/dist/htmx.min.js` in the npm tarball) |
| Version | 2.0.11 (npm `latest` dist-tag when vendored on 2026-10-18; published 2026-09-22) |
| Source | `https://registry.npmjs.org/htmx.org/-/htmx.org-2.0.11.tgz` |
| Tarball integrity (npm `dist.integrity`, verified) | `sha512-Thx/WtpeOQqSrqBCw/A1cwGJGg4UrVa3+sW0GmrM3p4gJgO89ecH4qtbnyzDDWFvBTqjnIMCgELTNt636dtamA==` |
| Tarball shasum (npm `dist.shasum`) | `a85363c4c5af94cd634df04c4b83d06dd0e91aa7` |
| File digest (SRI form) | `sha384-2OatzQy1H+Zd/IIrjr1TcuDGqLXeHhbooAyJY1KdQMKnr4LZ22k31GBLdYKHmVjg` |
| File sha256 | `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717` |
| License | Zero-Clause BSD (0BSD), copied from the tarball as `htmx.LICENSE`. The minified file itself carries no header comment, so it is kept unmodified rather than edited to add one. |

Used on admin pages only (architecture §11.6), configured by the `<meta name="htmx-config">` that
`web.components.layout.htmx_headers()` emits: `selfRequestsOnly`, no `eval`, no indicator `<style>`
injection, no script tags in swapped content (CSP `script-src 'self'`, `style-src 'self'`).

### Updating

1. Read `dist.tarball` and `dist.integrity` of the new **2.0.x** version from
   `https://registry.npmjs.org/htmx.org` (stay on htmx 2: htmx 4 with fasthtml is untested).
2. Download the tarball into an empty scratch directory and check
   `sha512-$(openssl dgst -sha512 -binary htmx.org-X.tgz | base64 -w0)` equals `dist.integrity`.
3. Extract only `package/dist/htmx.min.js` and `package/LICENSE`, rename to `htmx-X.min.js`, update
   `HTMX_FILE` in `web/components/layout.py` and this table (recompute the file digests).
