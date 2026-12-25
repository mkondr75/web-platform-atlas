# Roadmap & Engineering Milestones

Web Platform Atlas is built incrementally with strict, machine-verifiable acceptance gates at every milestone. Every phase must clear external upstream oracles (`w3c/webref`, WPT, live Chromium/Blink) with zero tolerance for metric noise before moving to the next.

---

## Completed Foundation (`v0.1.0`)

* **Global Landscape Map:** 700+ specifications catalogued from `w3c/browser-specs` (`597` active browser specifications prioritized).
* **Core Modular SQLite SSOT (`db_v2/`):** `41` foundational specifications packaged as read-only SQLite databases (`170,283` extracted slots, `94.10%` slot / `93.22%` byte graph coverage, `8` DDL schemas).
* **Drift-Resilient Keying:** `orig_hash` (16B BLOB) validated across `31` historical revision transitions (`99.38%` survival on `whatwg-html` vs `1.83%` for positional `slot_id`).
* **Structural Oracle (`w3c/webref` curated):** `12 / 13` layers audited (`99.38%–100.00%` recall across headings, WebIDL, backrefs, CSS, CDDL).
* **First Executable Vertical Slice (HTML5 §13.2 + Base DOM, 0 regex):**
  * `L1` Input + Entities: `4,617 / 4,617` (`100.00%` tokens & parse errors).
  * `L2` Tokenizer: `7,046 / 7,046` (`100.00%` tokens & parse errors).
  * `L3` Tree Construction: `1,957 / 1,973` (`99.19%` total / `99.49%` non-JS).
  * Triple Oracle (`WPT × Chrome/159 × Ours`): `1,940 / 1,973` (`98.33%`) `TRIPLE_IDENTICAL`, `0` `ALL_THREE_DIFFER`, per-case SHA-256 ledger.

---

## Next Milestones

### Milestone 1 — Complete Structural Oracle (`13 / 13` WebRef) & Engine Bindings
1. **Close `spec_ids` (`13 / 13` WebRef):** Audit and bind the remaining `828,598` DOM `#id` entries from `w3c/webref` curated into `db_v2/store/`.
2. **Populate `impl_refs` (`spec_evidence.sql`):** Map verified `#anchor` specification units directly to Chromium/Blink, Gecko, and WebKit source files for cross-engine traceability.

### Milestone 2 — C++20 Reference Engine Slice
1. Port the table-driven HTML5 §13.2 slice (`L1 + L2 + L3`, driven by `html5_spec_tables.json`, 0 regex) from Python to a minimal, auditable C++20 reference library.
2. Verify the C++20 build against the exact same `8,880`-case `html5_oracle_tests.db` and `WPT × Chrome × C++` triple-oracle SHA-256 ledger.

### Milestone 3 — Horizontal Executable Slices (URL & CSS Syntax)
1. **WHATWG URL Standard:** Extract declarative URL tables and build a deterministic 0-regex URL parser verified against WPT `url/resources/urltestdata.json`.
2. **W3C CSS Syntax Level 3:** Extract tokenizer/parser state tables and verify against WPT CSS syntax suites.

### Milestone 4 — Full Active Browser Corpus (`41 → 597` Specs)
1. Scale automated daily ingestion, revision diffing, and structural auditing from the `41` core specs to all `597` active browser specifications tracked in `w3c/browser-specs`.
2. Publish reproducible versioned SQLite snapshots and drift ledgers as open digital infrastructure.
