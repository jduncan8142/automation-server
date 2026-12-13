# Sample site brand files

The asset files here (`.svg`, `.png`, `.ico`, `.webp`, `.woff2`/`.woff`; not this README, never
symlinks) are copied into `<data_dir>/brand/` by `automation-server init --from examples/sample-site` and served
at `/brand/<file>`. The site supplies the artwork; nothing here ships inside the package.

| File | Used for | Notes |
|---|---|---|
| `logo.svg` | header logo on light backgrounds | SVG preferred; a square mark or a wordmark up to 4:1 wide, legible at 32 px tall (44 px on kiosks) |
| `logo-dark.svg` | header logo on dark backgrounds (kiosks default to dark) | optional; falls back to `logo.svg` |
| `favicon.svg` | browser tab icon, web manifest | square |
| `fonts/*.woff2` | optional brand font | list them in `brand.font_files` and set `brand.font_family` |

After adding files, enable them in `config.toml` under `[brand]` (`logo`, `logo_dark`, `favicon`,
`font_family`, `font_files`) and set `accent` to the real brand colour (the current value is a
placeholder marked `EDIT ME`). Restart the service; the Admin → Brand page shows a preview and warns
when the accent's contrast is below 4.5:1.
