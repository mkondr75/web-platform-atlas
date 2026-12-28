# Contributing to Web Platform Atlas

Thank you for your interest in contributing to **Web Platform Atlas**. This project is built around deterministic verification against upstream web standards (`WHATWG`, `W3C`, `w3c/webref`, `WPT`, and live browser engines).

---

## 1. Local Environment

* **Python:** 3.11 or newer.
* **External Python dependencies:** `0` (standard library only).
* **No `pip install` or virtual environment is required.**

Clone the repository and verify syntax locally:

```bash
python -m compileall -q .
```

---

## 2. Running Verification Gates

Download `html5_oracle_tests.db` from [GitHub Releases](https://github.com/mkondr75/web-platform-atlas/releases) and place it in `laba_04/out/`.

```bash
# Layer 1 — Input Stream & Named/Numeric Entities (4,617 tests)
python laba_04/run_l1_gate.py --tests-db laba_04/out/html5_oracle_tests.db -o laba_04/out

# Layer 2 — HTML5 Tokenizer (7,046 tests across 13 WPT suites)
python laba_04/run_l2_gate.py --tests-db laba_04/out/html5_oracle_tests.db -o laba_04/out

# Layer 3 — Tree Construction & Base DOM (1,973 tests across 62 WPT suites)
python laba_04/run_l3_gate.py --tests-db laba_04/out/html5_oracle_tests.db -o laba_04/out
```

If local Chrome/Chromium is available, you can also run the 3-way SHA-256 verification against live Blink DOM:

```bash
python laba_04/verify_triple_oracle.py --tests-db laba_04/out/html5_oracle_tests.db -o laba_04/out
```

---

## 3. Engineering Invariants

1. **Zero Regex in Parser & Table Extraction (`laba_04/`):** Do not introduce `import re` in `laba_04/`. All state machines and table parsers must be deterministic and table-driven.
2. **Zero External Dependencies:** Keep all runtime and verification scripts strictly on the Python standard library.
3. **No Binary Databases in Git:** Never commit `*.db`, `*.sqlite`, or large `*/out/` artifacts (only the declarative `laba_04/out/html5_spec_tables.json` is tracked).
4. **Oracle-Backed Changes:** Behavioral changes to the parser or extractors must be backed by measurable results against official WPT / `w3c/webref` / live browser oracles, not ad-hoc assertions.

---

## 4. Opening a Pull Request

1. Fork the repository and create a focused branch from `main`.
2. Ensure all CI checks pass (`compileall`, zero-regex guard, and parser smoke tests).
3. Fill out the Pull Request template checklist and include measured before/after gate numbers where applicable.
4. Contributions are accepted under **Apache-2.0** (code) and **CC-BY-4.0** (schemas/tables/docs).
