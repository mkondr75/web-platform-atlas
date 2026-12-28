# HTML5 §13.2 Executable Vertical Slice — Evidence Report

> **Scope:** WHATWG HTML §13.2 (Parsing HTML documents) + WHATWG Infra — 3-layer deterministic parser (`L1 + L2 + L3`), **0 regex**, 0 external Python dependencies (Python stdlib only).  
> **Live Browser Oracle:** `Chrome/159.0.8154.108` (`--headless=new` over Chrome DevTools Protocol `127.0.0.1:9222`).

---

## 1. Architecture of the Vertical Slice (`laba_04/`)

The vertical slice is strictly separated into three operational contours:

### A. Production Runtime (Code + 1 Declarative Data File)
* **Declarative spec tables (`laba_04/out/html5_spec_tables.json`, 260,704 bytes):** Extracted directly from `db_v2/store/specs/whatwg-html.db` and `whatwg-infra.db` by `laba_04/extract_html5_tables.py` (no manual transcription):
  * `2,231` named character references, `27` Windows-1252 replacements (`0x80..0x9F`), `5` ASCII whitespace code points;
  * Element categories (`83` HTML / `6` MathML / `3` SVG `special`, `14` `formatting`, `13` `void`, `2` `rawtext`, `2` `rcdata`, `1` `template`);
  * SVG/MathML camelCase adjustment tables (`svg_tags`, `svg_attrs`, `mathml_attrs`);
  * Registry of `84` tokenizer states and `22` tree-construction insertion modes.
* **L1 (Input Stream & Entities):** `input_stream.py`, `entities.py` — newline normalization, WHATWG Infra predicates, lazy parse-error tracking, and Trie-based (`maximum munch`) entity decoding.
* **L2 (Tokenizer):** `tokenizer.py`, `tokenizer_doctype.py` — full table-driven state machine including `RCDATA`, `RAWTEXT`, `Script data` (escaped / double-escaped), `PLAINTEXT`, `DOCTYPE`, `CDATA`, and WHATWG HTML 2026 `Processing instruction *` states (`13.2.5.72..76`).
* **L3 (Tree Construction & DOM):** `dom.py`, `tree_core.py`, `tree_modes_head.py`, `tree_modes_body.py`, `tree_modes_table.py`, `tree_foreign.py` — open elements stack, scope barriers, foster parenting, active formatting elements (Noah's Ark), Adoption Agency Algorithm, foreign content (SVG/MathML), and canonical `html5lib` tree serializer.

### B. Build-Time Extraction & Executable Oracle Packaging
* `laba_04/extract_html5_tables.py` — regenerates `html5_spec_tables.json` directly from local SQLite spec databases.
* `laba_04/pack_executable_oracle.py` — builds `html5_executable_oracle.db`, binding `16 / 16` parser modules and functions to verified `#anchor` targets in `whatwg-html.db` and `whatwg-infra.db` with file SHA-256 hashes and gate metrics.

### C. Verification Oracles (Test-Time Only)
* `laba_04/build_html5_tests_db.py` — indexes `8,880` official tests (`6,824` tokenizer + `1,973` tree-construction + `83` encoding) from `html5lib-tests` and WPT into `html5_oracle_tests.db` with `118 / 118` verified spec anchors.
* `laba_04/run_l1_gate.py`, `run_l2_gate.py`, `run_l3_gate.py` — deterministic exact-match gates.
* `laba_04/cef_dom_oracle.py` & `laba_04/verify_triple_oracle.py` — live headless Chrome/Blink calibration and 3-way SHA-256 cross-verification (`WPT × Chrome/159 × Ours`).

---

## 2. Verification Matrix (Measured Results)

All gates enforce **exact byte-for-byte comparison** (tokens + parse-error code sequence for L1/L2; canonical `html5lib` tree dump + SHA-256 for L3 and Triple Oracle). No custom unit assertions substitute for upstream WPT / browser oracles.

| Gate | Official Suite | Acceptance Criterion | Measured Result | Duration |
|---|---|---|---|---|
| **4.0 WPT Test Indexing** | `html5lib-tests` + WPT `resources/*.dat` | `0` parse errors, `100%` verified anchors | **8,880** cases, **118 / 118** anchors, `0` errors | `0.47s` |
| **4.1 Chrome/Blink Calibration** | `1,973` WPT `tree_cases` | `>= 99%`, `0` eval errors | **1,955 / 1,973 (99.09%)**, `0` eval errors | `2.74s` |
| **4.2 Table Extraction (§13.2)** | `whatwg-html.db` + `whatwg-infra.db` | All tables extracted from SSOT | `2,231` entities, `84` states, `22` modes | `0.10s` |
| **4.3 Layer L1 Gate** | `namedEntities` + `numericEntities` + `entities` | `100.0%` tokens + `100.0%` errors | **4,617 / 4,617 (100.00%)** tokens & errors | `0.09s` |
| **4.3 Layer L2 Gate** | All `13` standard `tokenizer/*.test` suites | `100.0%` tokens + `100.0%` errors | **7,046 / 7,046 (100.00%)** tokens & errors | `0.11s` |
| **4.3 Layer L3 Gate** | All `62` `tree-construction/*.dat` suites | `>= 99%` exact DOM tree dump | **1,957 / 1,973 (99.19%** total / **99.49%** non-JS) | `0.14s` |
| **4.3+ Triple Oracle Proof** | `WPT × Chrome/159 × Ours` (`1,973` cases) | `ALL_THREE_DIFFER == 0` | **1,940 / 1,973 (98.33%)** `TRIPLE_IDENTICAL`, **0** `ALL_THREE_DIFFER` | `2.71s` |
| **4.4 Executable Oracle** | `whatwg-html.db` + `whatwg-infra.db` | `100%` verified `#anchor` bindings | **16 / 16** verified, `0` unverified | `0.15s` |

---

## 3. Triple Oracle Breakdown (`1,973` WPT Tree Cases)

Source artifact: `triple_oracle_proof.jsonl` (`1,973` line-delimited JSON records containing `case_id`, `sha256_wpt`, `sha256_chrome`, `sha256_ours`, `verdict`).

| Triple-Verification Verdict | Cases | Share | Interpretation |
|---|---:|---:|---|
| **`TRIPLE_IDENTICAL` (`WPT == Chrome == Ours`)** | **1,940** | **98.33%** | Byte-identical DOM tree and SHA-256 across all three independent systems |
| **`OURS_EQ_WPT_ONLY` (`Ours == WPT != Chrome`)** | **17** | **0.86%** | Our parser matches upstream WPT where headless Chrome diverges (e.g., `scripting=off` / `<noscript>` / serializer edge cases) |
| **`CHROME_EQ_WPT_ONLY` (`Chrome == WPT != Ours`)** | **15** | **0.76%** | Known out-of-scope static boundaries (e.g., `<script>` execution / active mutation cases) |
| **`OURS_EQ_CHROME_NOT_WPT` (`Ours == Chrome != WPT`)** | **1** | **0.05%** | Both our parser and Chrome/159 agree against an older WPT fixture |
| **`ALL_THREE_DIFFER`** | **0** | **0.00%** | Zero three-way divergences across the entire corpus |

---

## 4. Explicit Scope Boundaries

This slice validates static HTML5 §13.2 tokenization, tree construction, and foreign-content (SVG/MathML) DOM building. It intentionally does **not** implement:
* JavaScript execution (`<script>` evaluation and `document.write()` re-entrancy),
* DOM Events dispatch or MutationObservers,
* CSS tokenization, cascade, or layout.
