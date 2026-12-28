# 2026-12-25 — Grand Cleanup (`4.17 GB → 952 MB`) & Why Git Is a Versioning Tool, Not a Material Delivery CDN

**Release tag:** [`v0.2.0`](https://github.com/mkondr75/web-platform-atlas/releases/tag/v0.2.0)  
**Repository:** [`mkondr75/web-platform-atlas`](https://github.com/mkondr75/web-platform-atlas)

---

## 1. The Lesson: Git Is for Versioning Code, Not Delivering Massive Test Corpora

When building a spec-driven verification pipeline across `41` W3C/WHATWG/ECMA specifications, it is tempting to pull upstream datasets (`web-platform-tests/wpt`, `w3c/webref`) by running `git clone` or `git sparse-checkout` directly into the working tree.

In practice — especially with **WPT** — using Git as a material delivery mechanism fails catastrophically:

* **Filesystem & I/O collapse:** Even a partial WPT sparse checkout dumps **44,000+ tiny loose files** onto disk (`~142 MB` of working tree + packfile overhead). On Windows/NTFS, `git pull` stalls for minutes, directory walks crawl, index corruption leaves half-checked-out trees, and every AST/file scanner has to be shielded from tens of thousands of foreign files.
* **Same bloat in `w3c/webref`:** Keeping an unpacked git mirror of `w3c/webref` burned `209 MB` of loose JSON files on disk, whereas the exact same `curated` branch packed as a single archive is **`16.47 MB`** (`-92%`).
* **Manual download drift:** Ad-hoc archives (`html5lib-tests.zip`, `MANIFEST-*.json.gz`, undated spec HTML copies) inevitably scatter across folders, duplicate older snapshots, and break reproducibility when a single path changes.

**Architectural rule adopted in `v0.2.0`:**
> **Git versions source code, schemas, and small declarative configs. External specifications, test suites, and compatibility datasets are delivered as immutable, SHA-256-verified archive snapshots (`1 FULL` per source) and read directly in RAM without unpacking loose trees onto disk.**

---

## 2. The New Material Delivery & Storage Pipeline (`1 FULL` + Streaming Tarballs)

All external ingestion is now unified and automated inside `fetchers/` with zero manual downloads:

| Source | Automated Fetcher | Storage Format (`1 FULL`) | Size | How Consumers Read It |
|---|---|---|---:|---|
| **41 Specifications** (`.html` + `.bs`/`.wattsi`) | `fetchers/fetch_specs.py` | `fetchers/downloads/<spec>_YYYYMMDD.*` + `master_downloads.json` | `116.9 MB` | `compiler/html_slot_extractor.py`, `db_v2/pack_specs_v2.py` |
| **WPT Test Slice** (`52` paths, `38` specs, `57,343` files + `css/reference/`) | `fetchers/fetch_wpt_snapshot.py` | Single `wpt-slice-YYYY-MM-DD-<sha>.tar.gz` + `latest.json` | `18.01 MB` | Read directly from `.tar.gz` in RAM (`0` loose files on disk) |
| **WPT Official Manifest** | `fetchers/fetch_external_bundles.py --only wpt_manifest` | `MANIFEST-<sha>.json.gz` + `wpt_manifest_latest.json` | `5.87 MB` | GitHub Releases API → WPT reftest runner |
| **html5lib-tests** (tokenizer + encoding) | `fetchers/fetch_external_bundles.py --only html5lib` | `html5lib-tests.zip` + `manifest.json` | `0.12 MB` | `laba_04/build_html5_tests_db.py` (in-RAM `zipfile`) |
| **w3c/webref curated** (`776` specs) | `fetchers/fetch_external_bundles.py --only webref_curated` | `webref-curated.tar.gz` + `manifest.json` | `16.47 MB` | `webref/build_webref_curated_db.py` → `webref_curated.db` (`326.23 MB`) |
| **MDN Browser Compat Data** (`v8.1.14`) | `fetchers/fetch_external_bundles.py --only mdn` | `data.json` + `manifest.json` | `20.29 MB` | `fetchers/index_mdn_to_evidence.py` → `db_v2/store/evidence/*.db` |

### Zero-Unpack Consumers
* **`fetchers/index_wpt_from_snapshot.py`** streams `34,665` HTML/JS files directly from `wpt-slice-*.tar.gz` and writes `11,894` verified WPT links into `db_v2/store/evidence/<spec_id>.db`.
* **`fetchers/index_mdn_to_evidence.py`** (new in `v0.2.0`, 0 regex) indexes `@mdn/browser-compat-data` (`v8.1.14`) directly into per-spec `db_v2/store/evidence/<spec_id>.db`, raising MDN coverage from `3,847` to **`7,170` entries (`+3,323` across `39/41` specs)** in `1.8s`.
* **`laba_04/build_html5_tests_db.py`** now reads all `1,973` WPT tree-construction `*.dat` suites directly from `wpt-slice-*.tar.gz` alongside `html5lib-tests.zip`, rebuilding all `8,880` tests (`118/118` verified spec anchors) in `1.69s` with zero unpacked WPT directories.
* **`db_v2/build_fts_index.py`** refreshes FTS5 search tables (`25,637` glossary rows + `7,374` chapters) in `0.31s`.

---

## 3. Grand Cleanup Results (`4,167.5 MB → 952.6 MB`, `-77.1%`, Zero Data Loss)

Before restructuring, the active workspace had accumulated `4.17 GB` across unpacked Git mirrors (`44,280` WPT files + `webref/repo`), legacy monolithic SQLite copies, historical compiler intermediate dumps, undated spec duplicates, and superseded prototype scripts.

Cleanup ran in **4 deterministic, SHA-256-verified waves** (everything archived into an external off-workspace tar store with a single manifest and one-command `--restore`):

| Metric | Before Grand Cleanup | After Grand Cleanup (`v0.2.0`) | Delta |
|---|---:|---:|---:|
| Active workspace footprint | `4,167.5 MB` | **`952.6 MB`** | **`-77.1%`** |
| Unpacked WPT loose files on disk | `44,280` files (`141.9 MB`) | **`0`** (`18.01 MB` `.tar.gz`) | **`-100%` loose files** |
| Unpacked `webref/repo` on disk | `209.3 MB` | **`0`** (`16.47 MB` `.tar.gz`) | **`-92.1%`** |
| Pending archive/duplicate materials | `140` (`560.5 MB`) | **`0` (`0.0 MB`)** | Clean `1 FULL` SSOT |
| MDN BCD entries in `evidence/*.db` | `3,847` | **`7,170`** (`39/41` specs) | **`+86.4%`** |
| FTS5 indexed rows (`glossary` + `chapters`) | `20`-spec snapshot | **`25,637` + `7,374`** (`41` specs) | Full corpus |
| Superseded / orphan `.py` scripts | `25` legacy/orphan files | **`0`** (archived cleanly) | Clean AST index |

---

## 4. What Ships in `v0.2.0`

* New zero-regex ingestion & indexing scripts: `fetch_wpt_snapshot.py`, `fetch_external_bundles.py`, `index_wpt_from_snapshot.py`, `index_mdn_to_evidence.py`, and `db_v2/build_fts_index.py`.
* Updated `laba_04/build_html5_tests_db.py` (reads WPT tree-construction `*.dat` directly from `.tar.gz` via `latest.json`).
* Fail-Fast guard on `compiler/entity_taxonomy.json` in `html_slot_extractor.py` (eliminates silent empty-rule fallback).
* Fresh `atlas-store-41specs-v0.2.0.tar.gz` release archive with updated `evidence/*.db` (`7,170` MDN + `11,894` WPT) and full 41-spec FTS5 indexes.
