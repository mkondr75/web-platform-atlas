# 2026-12-28 — Scaling to 64 Specifications, WPT Chrome PNG Previews (`wpt_previews.db`), and Honest CSS Engine Stress-Test Diff (`12` vs `62` Suites)

**Release tag:** [`v0.3.0`](https://github.com/mkondr75/web-platform-atlas/releases/tag/v0.3.0)  
**Repository:** [`mkondr75/web-platform-atlas`](https://github.com/mkondr75/web-platform-atlas)

---

## 1. Why Expand from 41 to 64 Specifications (Graph Closure Audit)

Graph closure analysis over `w3c/webref` curated (`775` specifications, `843` CSS properties) showed that our `41`-spec baseline had a structural asymmetry:

* Non-CSS core (`23` specs: HTML, DOM, ECMAScript, Fetch, WebIDL, URL, Infra, etc.) was already tightly closed (`375` dangling references outside the corpus).
* CSS core (`18` specs) accounted for **`66.8%` (`753 / 1,128`)** of all real dangling references and covered only **`77 / 843` (`9.1%`)** CSS properties locally.
* In addition, auditing `seriesComposition = "delta"` specifications revealed a subtle trap: `mediaqueries-5` and `css-text-4` are delta specs that normatively depend on `mediaqueries-4` and `css-text-3` — taking a delta without its full base creates orphaned references.

To close CSS core cleanly in one synchronized snapshot, we added **`+23` CSS specifications (`41 → 64`, `+18.6 MB` raw HTML)** across 4 engine-aligned waves — all verified against `w3c/browser-specs` (`w3c/csswg-drafts`, `Overview.bs`):

| Wave | Added Specifications (`+23`) | Purpose |
|---|---|---|
| **W1A (`+7`)** | `css-display-4`, `css-cascade-5`, `css-sizing-4`, `css-variables-2`, `css-conditional-3`, `mediaqueries-4`, `mediaqueries-5` | Level sync + `@supports`, `@media` (full+delta), `@layer`, `var()` |
| **W1B (`+9`)** | `css-backgrounds-3`, `css-borders-4`, `css-overflow-3`, `css-inline-3`, `css-text-3`, `css-text-4`, `css-position-3`, `css-tables-3`, `css-pseudo-4` | Box/Inline/Text (full+delta), abspos, tables, borders, paint |
| **W2 (`+3`)** | `css-grid-2`, `css-flexbox-2`, `css-gaps-1` | Modern Grid / Flexbox / Gaps layout specs |
| **W3 (`+4`)** | `css-color-5`, `css-ui-4`, `css-lists-3`, `css-logical-1` | Secondary static CSS modules (`50%` of all CSS properties) |

We deliberately excluded toxic graph hubs and out-of-scope domains for now (e.g., `css-typed-om-1` closes only `8` links while dragging in `+393` external dangling references; Houdini, animations/transforms, vertical writing/ruby, and print pagination stay frozen out of the core wave).

---

## 2. Corpus & Atlas Diff: `v0.2.0` (`41` Specs) → `v0.3.0` (`64` Specs)

All `64` specifications, `w3c/webref` curated, `w3c/browser-specs`, WPT (`66e15b9aa6` / `merge_pr_67196`), and MDN BCD were fetched and compiled in one synchronized pass via `fetchers/run_full_fetch.py` (`0` fetch errors, `0` missing CEF oracle chapters across all `64` specs, `0` rejected slots, `0` FK violations):

| Metric | `v0.2.0` (`41` specs) | `v0.3.0` (`64` specs) | Delta |
|---|---:|---:|---:|
| Specifications in `db_v2/store/` | `41` (`18` CSS) | **`64`** (`41` CSS) | **`+23` CSS specs** |
| Extracted slots (`html_slot_extractor.py`) | `170,283` | **`202,956`** | **`+32,673` (`+19.2%`)** |
| Unique glossary targets (`glossary_en.db`) | `25,637` (`18,531` dfns) | **`29,527`** (`20,749` dfns) | **`+3,890`** |
| Linked WPT tests (`evidence/*.db`) | `11,894` | **`21,423`** | **`+9,529` (`+80.1%`)** |
| Linked MDN BCD entries (`evidence/*.db`) | `7,170` (`39/41` specs) | **`8,799`** (`61/64` specs) | **`+1,629` (`+22.7%`)** |
| WPT slice archive (`wpt-slice-*.tar.gz`) | `57,343` files (`52` paths) | **`71,412`** files (`73` paths, `61` specs) | **`+14,069` files** |
| `webref_curated.db` mapped local specs | `41 / 41` | **`64 / 64`** (`0` FK errors) | **`+23`** |
| `laba_02` `spec_def` recall (`webref` curated) | `328 / 330` (`99.39%`) | **`819 / 828`** (`98.91%`) | **`+491` CSS/HTML cards** |
| `laba_02` `autolinks` recall | `4,932 / 4,933` (`99.98%`) | **`7,228 / 7,237`** (`99.88%`) | **`+2,296` links** |
| `laba_02` call-graph `dangling_external` | `5,551` | **`5,032`** | **`-519` (`-9.3%`)** |
| CSS corpus graph closure (honest universe) | `57.72%` (`77` props) | **`86.2%`** (`417` props) | **`+28.5 pp` (`+340` props)** |

---

## 3. WPT Visual Previews: Content-Addressed `wpt_previews.db` (Text + Chrome PNG)

Previously, inspecting a WPT test inside the Atlas UI showed only its HTML/CSS source code from `wpt-slice-*.tar.gz`. In `v0.3.0`, we added a dedicated read-only preview database (**`db_v2/store/wpt_previews.db`**, DDL in `db_v2/schemas/wpt_previews.sql`, built by `db_v2/pack_wpt_previews.py`):

* **100% deterministic hash resolution:** Every `case_hash` from the Chrome oracle resolves back to its canonical WPT `test_path` and `refs` via `MANIFEST-*.json.gz` (`0` unresolved hashes out of `22,203` tests).
* **Content-addressed PNG deduplication (`png_blobs` keyed by `png_sha256`):** Because thousands of WPT reftests share identical `*-ref.html` references or render identical `100×100` green squares, deduplication compressed **`262.58 MB`** of raw Chrome PNGs down to **`97.42 MB`** (`13,045` unique blobs, **`62.9%` savings**).
* **Final footprint & coverage:**
  * **`wpt_previews.db`:** **`119.3 MB`**, **`22,203`** WPT tests with Chrome `800×600` PNG renders (**`18,694`** paired with their `Ref` PNG + `reftest_checks` match verdict) across **`61`** CSS suites, `0` FK violations.
  * **Atlas `evidence/*.db` visual coverage:** jumped **`4.6×`** from `1,847` to **`8,454`** spec-linked WPT tests with live side-by-side `Test` vs `Ref` graphics directly above the test source code.

---

## 4. Honest CSS Engine Stress-Test Diff (`laba_09` `C2–C8`): `12` Suites (`12,325`) → `62` Suites (`21,352`)

To measure where our zero-dependency Python CSS/Layout/Paint engine actually breaks when leaving the comfortable `12`-folder baseline, we ran the **exact same unmodified engine** across the expanded `64`-spec visual batch (`batch_visual_64_plus_evidence`: **`21,352` cases** = `14,839` `dev` + `6,513` `holdout` across **`62` CSS suites**, `0` fake passes, `0` XML fallbacks):

| Gate / Layer | Split | Baseline (`41` specs / `12` suites) | Expanded (`64` specs / `62` suites) | Honest Delta |
|---|---|---:|---:|---:|
| **C2 Selectors** (`static pass`) | `dev` | `20,697 / 20,704` (**`99.97%`**, `7,920` pages) | `42,098 / 42,107` (**`99.98%`**, `13,682` pages) | **`+0.01 pp`** (`2×` selectors; `+1` parse fail `:target-current`, `+2` `css-namespaces`) |
| **C2 Selectors** (`all pass`) | `dev` | `21,977 / 22,436` (**`97.95%`**) | `48,863 / 49,396` (**`98.92%`**) | **`+0.97 pp`** (lower JS noise ratio) |
| **C3 Computed** (`checks_pass`) | `dev` | `99.88%` (`7.07M` checks, `8,621` pages) | **`99.69%`** (`14.08M` checks, `14,763` pages) | **`-0.19 pp`** |
| **C3 Computed** (`pure_non_initial`) | `dev` | **`97.58%`** (`298,004 / 305,403`) | **`95.42%`** (`718,536 / 753,038`) | **`-2.16 pp`** (top gaps: `display`, `writing-mode`, `border-*-width`, `overflow-x/y`) |
| **C3 Computed** (`pure_non_initial`) | `holdout` | **`97.04%`** (`154,352 / 159,058`) | **`95.45%`** (`331,724 / 347,555`) | **`-1.59 pp`** (`dev ≈ holdout`, zero overfitting) |
| **C4 Box Model** (`pure_block pages exact`) | `dev` | **`89.33%`** (`268 / 300`) | **`85.53%`** (`520 / 608`) | **`-3.80 pp`** (`2×` pure-block pages) |
| **C4 Box Model** (`pure_block pages exact`) | `holdout` | **`87.07%`** (`101 / 116`) | **`83.03%`** (`230 / 277`) | **`-4.04 pp`** (`boxes_exact`: `91.40% → 84.80%`, `-6.60 pp`) |
| **C4 Box Model** (`subtrees exact`) | `dev / holdout` | `94.29%` / `93.63%` | **`90.96%`** / **`88.26%`** | **`-3.33 pp`** / **`-5.37 pp`** |
| **C5 Margin Collapse** (`vmargin y_exact`) | `dev` | `96.48%` (`274 / 284`), boxes `97.05%` | **`94.08%`** (`461 / 490`), boxes **`94.48%`** | **`-2.40 pp`** / **`-2.57 pp`** (new diffs in `cssom-view`, `css-viewport`) |
| **C6 Inline / Ahem** (`subtrees exact`) | `dev` | **`84.40%`** (`644 / 763`), boxes `81.18%` | **`71.43%`** (`1,135 / 1,589`), boxes **`71.20%`** | **`-12.97 pp`** (hardest hit: `css-text` & `css-inline`) |
| **C6 Inline / Ahem** (`subtrees exact`) | `holdout` | **`83.39%`** (`256 / 307`), boxes `85.43%` | **`72.64%`** (`454 / 625`), boxes **`77.82%`** | **`-10.75 pp`** (`multiline_cr`: `43.2%` dev / `30.0%` holdout) |
| **C8 Paint** (`pixels_exact_pct`) | `dev` | `88.24%` (`350` pages: `48` exact / `125` ≥99%) | **`91.45%`** (`658` pages: `161` exact / `264` ≥99%) | **`+3.21 pp`** (cleaner static pool, `+8` missing-paint in `css-grid`/`css-sizing`) |
| **C8 Paint** (`pixels_exact_pct`) | `holdout` | `89.87%` (`166` pages: `16` exact / `62` ≥99%) | **`91.22%`** (`327` pages: `72` exact / `125` ≥99%) | **`+1.35 pp`** (`dev ≈ holdout`) |

### Key Engineering Takeaways

1. **Zero overfitting verified:** `dev` and blind `holdout` stay within `~0.03–2.5 pp` across `C3`, `C4`, `C6`, and `C8` even after doubling the test surface from `12` to `62` CSS suites.
2. **Where reality actually hurts (exact next roadmap):**
   * **Priority 1 — `C6 Inline / Text` (`-12.97 pp`):** Bringing `css-text` (`1,696` cases) and `css-inline` (`372` cases) into the gate exposed real line-breaking, `white-space`, and multiline `ClientRects` gaps (`43.2%` dev / `30.0%` holdout). With `css-text-3`, `css-text-4`, and `css-inline-3` now indexed in `db_v2/store/`, fixes can be driven directly from spec algorithms.
   * **Priority 2 — `C4 Box Model` (`-3.80 pp` dev / `-6.60 pp` holdout boxes) & `C5 Margin Collapse` (`-2.40 pp`):** Exposed `css-sizing`, `css-viewport`, `cssom-view`, and `overflow` edge cases.
   * **Priority 3 — `C3 Computed` (`-2.16 pp` non-initial):** Exposed `display` (`flex`/`grid`/`table` keywords), `writing-mode`, `border-*-width`, and `overflow-x/y` computed-value rules.
   * **Strengths confirmed:** `C2 Selectors` (`99.98%` static across `42,107` selectors) and `C8 Paint` (`91.45%` / `91.22%` exact pixels across `985` pages) scaled cleanly to the 64-spec surface.

---

## 5. What Ships in `v0.3.0`

* **64-spec SSOT archive:** `atlas-store-64specs-v0.3.0.tar.gz` (`64` `specs/*.db`, `64` `evidence/*.db` with `21,423` WPT + `8,799` MDN BCD, `29,527` glossary targets, FTS5 indexes).
* **Standalone Chrome PNG preview asset:** `wpt_previews.db` (`119.3 MB`, `22,203` WPT tests, `18,694` ref PNGs, `62.9%` SHA-256 deduplication savings).
* **New pipeline & analytics tools (0 regex, stdlib-only):** `fetchers/run_full_fetch.py`, `db_v2/pack_wpt_previews.py`, `db_v2/schemas/wpt_previews.sql`, and the `laba_10/` corpus/WPT X-ray suite (`audit_spec_closure.py`, `xray_wpt_css.py`, `css_feature_scanner.py`, `export_wpt_batch.py`).
