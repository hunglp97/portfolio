# HLP Data: Commercial Web Data Feeds & Market Intelligence

Static B2B storefront and documentation for [hlpdata.com](https://hlpdata.com), built in plain HTML, CSS and vanilla JavaScript with zero frontend build step and zero browser storage.

## Site Structure

- `index.html`: Homepage: daily luxury tracker chart, weekly readings and plans first, then the dataset catalog, sample inspector, charts and buyer FAQ. Text between `<!-- tracker:NAME:start/end -->` marks and in `data-lt` spans is rewritten daily by `scripts/update_luxury_tracker.py`; do not edit it by hand.
- `luxury-tracker.html`: Daily Bergdorf Goodman tracker, written by the same script with `api/luxury-tracker.json`. Its three-store comparison (`<!-- stores:NAME:start/end -->` marks, `api/luxury-stores.json`) is written nightly by `scripts/update_store_comparison.py`.
- `datasets/index.html` & `datasets/*.html`: Full searchable, sortable catalog and individual product pages (synced automatically by `databoutique-pilot`).
- `retail-report.html`: notice that the Portugal Retail Brand Report closed on 2026-12-24 (old links still land here).
- `custom-data.html`: Custom extraction quote form (`api.hlpdata.com/api/leads`).
- `api.html`: REST API and Amazon S3 delivery reference.
- `about.html`, `terms.html`, `privacy.html`, `404.html`: Operator details, commercial licensing and zero-storage privacy policy.
- `partials/`: Shared `<head>` assets (`assets.html`), header (`header.html`), footer (`footer.html`) and `ASSET_VERSION`.
- `samples/` & `downloads/`: Public CSV samples and report deliverables.

## Local Workflow

```bash
# Sync shared header/footer/assets across all 24 site pages
python3 scripts/sync_layout.py

# Run static HTML, link, accessibility and em-dash checks
python3 scripts/lint_site.py

# Verify script syntax
node --check script.js

# Preview locally
python3 -m http.server 8000 --bind 127.0.0.1
```

## Contact

- Sales & custom feeds: `sales@hlpdata.com`
- Portal: https://hlpdata.com
