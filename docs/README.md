# Web Platform Atlas

[![CI](https://github.com/mkondr75/web-platform-atlas/actions/workflows/ci.yml/badge.svg)](https://github.com/mkondr75/web-platform-atlas/actions/workflows/ci.yml)
[![Docs & Devlog](https://img.shields.io/badge/docs-GitHub%20Pages-blue)](https://mkondr75.github.io/web-platform-atlas/)
[![Release](https://img.shields.io/badge/release-v0.3.0-informational)](https://github.com/mkondr75/web-platform-atlas/releases/tag/v0.3.0)
[![License](https://img.shields.io/badge/license-Apache--2.0%20%2F%20CC--BY--4.0-green)](https://github.com/mkondr75/web-platform-atlas/blob/main/LICENSE)

The modern web platform rests on 700+ living specifications (WHATWG, W3C, TC39) that change daily. Because these specifications are authored as human prose rather than machine-verifiable artifacts, independent browser engines, standards auditors, and tooling maintainers face a prohibitive barrier to entry—reinforcing browser monoculture. **Web Platform Atlas** is an open-source instrumental integrator and continuous drift monitor for web standards (Specifications + W3C WebRef + WPT + MDN), where deterministic, operator-governed reference code serves as a live validation layer against specification prose.

---

## Architecture: 6 Engineering Contours

```text
+-------------------------------------------------------------------------+
| 1. Material Fetchers (`fetchers/`)                                      |
|    838 spec map (w3c/browser-specs) / 64 core specs + CDP crawler       |
+------------------------------------+------------------------------------+
                                     v
+-------------------------------------------------------------------------+
| 2. Deterministic Slot & Entity Extractor (`compiler/`)                  |
|    Exact byte-offset slots, 12 canonical entity types, jargon glossary  |
+------------------------------------+------------------------------------+
                                     v
+-------------------------------------------------------------------------+
| 3. Modular SQLite SSOT (`db_v2/`)                                       |
|    1 spec = 1 read-only SQLite DB, 8 DDL schemas, 16B `orig_hash` keys  |
+------------------------------------+------------------------------------+
                                     v
+-------------------------------------------------------------------------+
| 4. Dual & Triple Oracles (`webref/`, `laba_02/`, `laba_04/`)            |
|    Structural oracle (w3c/webref curated) + WPT + Live Headless Chrome  |
+------------------------------------+------------------------------------+
                                     v
+-------------------------------------------------------------------------+
| 5. Executable Reference Slice (`laba_04/html5_parser/`)                 |
|    HTML5 §13.2 + base DOM (L1+L2+L3, 0 regex, 0 pip deps, 260 KB data)  |
+------------------------------------+------------------------------------+
                                     v
+-------------------------------------------------------------------------+
| 6. Open Read-Only API (`backend/open_api_server.py`)                    |
|    Zero-dependency HTTP/JSON server over `db_v2/store/`                 |
+-------------------------------------------------------------------------+
```

Zero external Python dependencies (Python 3.11+ standard library only). No regex (`import re`) in the HTML5 parser or table extraction pipeline.

---

## Hard Numbers (Reproducible Evidence)

| Dimension | Measured Fact | Verification Artifact |
|---|---|---|
| **Core Corpus (`v0.3.0`)** | **64** core specifications (`41` CSS + `23` HTML/DOM/JS/WebIDL/Fetch), **202,956** extracted slots, **29,527** glossary targets, **21,423** WPT links, **8,799** MDN BCD entries | `db_v2/pack_specs_v2.py`, [`docs/devlog/2026-12-28-corpus-64-specs-wpt-png-oracle-diff.md`](devlog/2026-12-28-corpus-64-specs-wpt-png-oracle-diff.md) |
| **WPT Chrome PNG Previews** | **22,203** WPT tests (`18,694` with Ref PNG) across `61` CSS suites in content-addressed `wpt_previews.db` (`119.3 MB`, **62.9%** SHA-256 dedup savings, `8,454` spec-linked evidence hits) | `db_v2/pack_wpt_previews.py`, `wpt_previews.db` |
| **Structural Oracle (`w3c/webref` curated)** | **12 / 13** structural layers audited (**99.38%–100.00%** recall across headings, WebIDL, backrefs, CSS definitions, CDDL rules) | `webref/build_webref_curated_db.py`, `laba_02/audit_*_vs_curated.py` |
| **Live Spec Drift Survival** | **99.38%** `orig_hash` (16B BLOB) key survival on `whatwg-html` over 2 weeks vs **1.83%** for positional `slot_id` (**99.00%** avg survival / **99.65%** effective recovery across **31** historical transitions) | `db_v2/simulate_live_update.py`, [`docs/LIVE_DRIFT_SURVIVAL.md`](LIVE_DRIFT_SURVIVAL.md) |
| **HTML5 L1 (Input + Entities)** | **4,617 / 4,617 (100.00%)** exact token match and **100.00%** exact parse-error sequence (`0.09s`) | `laba_04/run_l1_gate.py` |
| **HTML5 L2 (Tokenizer, 13 WPT suites)** | **7,046 / 7,046 (100.00%)** exact token match and **100.00%** exact parse-error sequence (`0.11s`) | `laba_04/run_l2_gate.py` |
| **HTML5 L3 (Tree Construction, 62 WPT suites)** | **1,957 / 1,973 (99.19%** total / **99.49%** non-JS, `0.14s`) — exceeding live `Chrome/159` (`1,955 / 1,973`, `99.09%`) | `laba_04/run_l3_gate.py` |
| **Triple Oracle (`WPT × Chrome/159 × Ours`)** | **1,940 / 1,973 (98.33%)** `TRIPLE_IDENTICAL`, **1,941 / 1,973 (98.38%)** `Ours == Chrome`, **0** `ALL_THREE_DIFFER` (`2.71s`, per-case SHA-256 ledger) | `laba_04/verify_triple_oracle.py`, `triple_oracle_proof.jsonl` |
| **Executable Oracle Bindings** | **16 / 16** parser modules/functions bound to verified `#anchor` targets in `whatwg-html.db` and `whatwg-infra.db` (`0` unverified) | `laba_04/pack_executable_oracle.py`, [`docs/HTML5_SLICE_REPORT.md`](HTML5_SLICE_REPORT.md) |

---

## Scope & Roadmap (Honest Boundaries)

**Current v0.1.0 scope:**
* Complete modular SQLite SSOT (`db_v2/store/`) for 41 foundational web specifications (WHATWG HTML, DOM, Infra, URL, Fetch, Encoding, Streams, WebIDL, W3C CSS/ARIA/SVG/WebCrypto/etc.).
* Deterministic HTML5 §13.2 parsing vertical slice (`laba_04/html5_parser/`) covers static document/fragment parsing and base DOM tree construction with 0 regex. It intentionally excludes DOM Events dispatch, CSS cascade/layout, and JavaScript execution (`<script>` evaluation).
* Remaining **1 / 13** `w3c/webref` curated structural layer (`spec_ids`, `828,598` DOM `#id` entries) is scoped for the next milestone.
* Engine source mapping (`impl_refs` table in `db_v2/schemas/spec_evidence.sql`, binding extracted `#anchor` units to Chromium/Blink, Gecko, and WebKit source files) is scoped for the next milestone.

**Planned next milestones:**
1. **WebRef 13 / 13 Completion (`spec_ids`):** Close the remaining `spec_ids` DOM `#id` structural layer against `w3c/webref` curated.
2. **Engine Source Mapping (`impl_refs`):** Populate `spec_evidence.sql:impl_refs` by binding verified `#anchor` units to Chromium/Blink, Gecko, and WebKit implementation files.
3. **C++ Reference Engine:** Port the table-driven HTML5 §13.2 slice from Python to a minimal, auditable C++20 reference implementation verified against the same triple oracle.
4. **Horizontal Spec Expansion:** Scale the executable validation slice to WHATWG URL, CSS Syntax Level 3, and expand the core SSOT from 41 specs toward the 597 active browser specifications tracked in `w3c/browser-specs`.

---

## Quick Verification (< 3 Seconds)

Download the `v0.3.0` release assets (`html5_oracle_tests.db`, `atlas-store-64specs-v0.3.0.tar.gz`, and optionally `wpt_previews.db`) from GitHub Releases and verify checksums against `SHA256SUMS.txt`.

1. **Place `html5_oracle_tests.db` into `laba_04/out/` and run the L2 WPT Tokenizer Gate (7,046 tests, ~0.11s):**
   ```bash
   python laba_04/run_l2_gate.py --tests-db laba_04/out/html5_oracle_tests.db -o laba_04/out
   ```

2. **Run the L3 WPT Tree Construction Gate (1,973 tests, ~0.14s):**
   ```bash
   python laba_04/run_l3_gate.py --tests-db laba_04/out/html5_oracle_tests.db -o laba_04/out
   ```

3. **Optionally run the live Triple Oracle against local Chrome/Chromium (`~2.7s`) or launch the Read-Only Open API:**
   ```bash
   python laba_04/verify_triple_oracle.py --tests-db laba_04/out/html5_oracle_tests.db -o laba_04/out
   python backend/open_api_server.py --store-dir db_v2/store --port 8080
   ```

---

## Documentation & Licenses

* [`docs/ARCHITECTURE.md`](ARCHITECTURE.md) — Modular SQLite SSOT design, 8 DDL schemas, and storage invariants.
* [`docs/HTML5_SLICE_REPORT.md`](HTML5_SLICE_REPORT.md) — Full evidence ledger for the HTML5 §13.2 executable vertical slice.
* [`docs/LIVE_DRIFT_SURVIVAL.md`](LIVE_DRIFT_SURVIVAL.md) — Quantitative analysis of `orig_hash` vs `slot_id` across 31 historical specification updates.
* Code is licensed under **Apache-2.0** ([`LICENSE`](https://github.com/mkondr75/web-platform-atlas/blob/main/LICENSE)). Schemas, declarative tables, and data snapshots are licensed under **CC-BY-4.0** ([`LICENSE-DATA`](https://github.com/mkondr75/web-platform-atlas/blob/main/LICENSE-DATA)).
