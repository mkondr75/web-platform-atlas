# Modular Specification Storage Architecture (`db_v2/`)

Web Platform Atlas replaces monolithic specification databases with a modular, read-only SQLite 3 storage architecture designed for continuous daily specification drift, deterministic byte-level traceability, and zero-dependency portability.

---

## 1. Core Engineering Invariants

1. **One Specification = One Read-Only SQLite Database (`db_v2/store/specs/<spec_id>.db`):**
   * Each specification is packaged independently. Updating `whatwg-html` touches only `specs/whatwg-html.db` and `catalog.db`, without rebuilding the rest of the corpus.
   * No artificial cross-spec sharding; SQLite `ATTACH` composes multiple databases on demand.

2. **Exact Source Traceability (`byte_start`, `byte_end`, `tokens_json`):**
   * Every extracted prose/structural slot retains its exact byte offsets into the upstream HTML snapshot, enabling lossless round-trip verification and deterministic diffing.

3. **Structural Normalization Instead of BLOB Compression:**
   * No per-row `spec_id` repetition inside individual spec databases.
   * `orig_hash` is stored as a compact **16-byte `BLOB`** (truncated SHA-256) rather than a 64-byte ASCII hex string.
   * Fragment URLs (`anchor_url`) are normalized via integer `anchor_id` tables.
   * Cross-spec glossary references (`slot_links`) bind to deterministic `int64 term_id` keys, allowing the glossary to scale independently of spec files.

4. **Drift-Resilient Primary Keys (`orig_hash` 16B BLOB + `semantic_id`):**
   * Positional `slot_id` integers collapse when upstream editors insert paragraphs at the top of a living standard (dropping to `1.83%` survival on `whatwg-html` over a 2-week window).
   * Annotations, overlays, and revision diffs key on `orig_hash` (16B BLOB) and `semantic_id` (`99.38%` survival on `whatwg-html`, `99.00%` average / `99.65%` effective recovery across 31 historical transitions). See [`LIVE_DRIFT_SURVIVAL.md`](LIVE_DRIFT_SURVIVAL.md).

5. **Hot / Cold Storage Tiering:**
   * **Hot (`store/specs/`):** Active browser specifications (`browser + good`) and normative sections.
   * **Cold (`store/archive/` + `tier='cold'`):** Discontinued standards, historical series levels, and low-churn appendices (`#acknowledgments`, `#references`, `#index`).

6. **Separated Evidence & Glossary Layers:**
   * Cross-spec glossary (`store/glossary_en.db`) is isolated from the lightweight `catalog.db` (`~1.4 MB`), enabling independent indexing of `25,637+` canonical definitions.
   * External verification evidence (`WPT`, `MDN BCD`, `impl_refs`) is stored per-spec in `store/evidence/<spec_id>.db`, decoupled from prose extraction.

---

## 2. Schema Layout (8 DDL Schemas)

All schemas live in `db_v2/schemas/` and target standard SQLite 3 (WAL-free read-only publication mode with `page_size = 4096`):

| Schema File | Target Database | Primary Role |
|---|---|---|
| `catalog.sql` | `store/catalog.db` | Corpus registry: `specs`, `spec_revisions`, `chapters`, corpus metadata |
| `glossary_en.sql` | `store/glossary_en.db` | Canonical cross-spec terminology (`dfn` terms, `int64 term_id`, usage graph) |
| `spec_core.sql` | `store/specs/<spec_id>.db` | Per-spec read-only core: `chapters`, `slots`, `units` (12 entity kinds), `anchors`, `slot_links` |
| `spec_evidence.sql` | `store/evidence/<spec_id>.db` | Per-spec external evidence: `wpt_links`, `mdn_bcd`, `impl_refs` bound by `anchor_id` |
| `lang_spec.sql` | `store/langs/<lang>/<spec_id>.db` | Optional localization layer keyed by `orig_hash` (16B BLOB) |
| `lang_glossary.sql` | `store/langs/<lang>/_glossary.db` | Optional glossary localization keyed by `term_id` |
| `user_overlay.sql` | `store/users/<user_id>.db` | Optional read-write local overlay (`edits`, `notes`, `study_state`) |
| `salt_inbox.sql` | `store/salt_inbox.db` | Optional community proposal and `reverify_queue` buffer |

---

## 3. Current Corpus Footprint (v0.1.0 Snapshot)

Measured from the `v0.1.0` 41-spec core snapshot (`db_v2/pack_specs_v2.py` + `db_v2/pack_evidence_v2.py`):

* **Specifications packaged:** `41` core specs (`170,283` total slots, `162,832` content slots).
* **`catalog.db`:** `1.44 MB`
* **`glossary_en.db`:** `27.56 MB` (`25,637` canonical terms)
* **`specs/*.db` (41 files):** `222.37 MB`
* **`evidence/*.db` (15 specs with WPT/MDN mappings):** `7.88 MB`
* **Structural graph coverage:** `94.10%` of slots (`93.22%` of prose bytes) linked into the cross-spec entity and anchor graph.
