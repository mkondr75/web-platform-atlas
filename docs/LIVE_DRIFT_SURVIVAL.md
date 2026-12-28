# Live Specification Drift Survival Report (`orig_hash` vs `slot_id`)

Web standards such as WHATWG HTML, DOM, and Fetch are living documents edited daily. Any downstream system that attaches annotations, test links, engine source mappings, or translations to specification paragraphs must survive continuous upstream drift without losing bindings.

---

## 1. Experimental Setup

* **Tool:** `db_v2/simulate_live_update.py`
* **Dataset:** **31** historical specification revision transitions captured across the core corpus, including real two-week drift windows on `whatwg-html` (`50,834 → 51,053` slots, `+219` net slot delta).
* **Compared Primary Key Strategies:**
  1. **Positional `slot_id`:** Sequential integer index assigned during extraction.
  2. **Content-Addressed `orig_hash` (16B BLOB):** Truncated SHA-256 digest of the normalized slot content, paired with a deterministic `reverify_queue` for minor inline edits.
  3. **Structural `semantic_id`:** Stable heading/definition anchor identifier for section-level notes and progress markers.

---

## 2. Quantitative Results

### Aggregate Across All 31 Historical Transitions
* **Naive positional `slot_id` average hit rate:** `81.40%`
* **Content-addressed `orig_hash` (16B BLOB) average survival:** **`99.00%`**
* **Effective recovery (`orig_hash` + `reverify_queue`):** **`99.65%`**
* **Section-level `semantic_id` survival:** **`100.00%`**

### Worst-Case Living Standard Stress Test (`whatwg-html`, `20261107 → 20261121`)
When upstream editors inserted paragraphs near the beginning of the 15 MB WHATWG HTML single-page document (`50,834` old slots → `51,053` new slots, `+219` delta):

| Keying Strategy | Surviving Bindings | Survival Rate |
|---|---:|---:|
| Positional `slot_id` | `931 / 50,834` | **`1.83%`** (catastrophic index shift) |
| Content-addressed `orig_hash` (16B BLOB) | `50,518 / 50,834` | **`99.38%`** |
| `orig_hash` + `reverify_queue` | `~50,753 / 50,834` | **`99.84%`** |

---

## 3. Architectural Consequence

Based on these measurements, `db_v2` enforces `orig_hash` (`BLOB`, 16 bytes) as the primary key for all slot-level overlays and revision diffs (`added` / `removed` / `changed`), while `semantic_id` anchors section-level metadata. Positional `slot_id` is strictly confined to intra-revision display ordering.
