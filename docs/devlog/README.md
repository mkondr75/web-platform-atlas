# Engineering Devlog

Chronological record of releases, verification gates, and architectural milestones for **Web Platform Atlas**. Every entry links directly to reproducible artifacts and measured metrics.

---

## 2026

* **[2026-12-28 — Scaling to 64 Specs, WPT Chrome PNG Previews & Honest CSS Engine Diff (`12` → `62` Suites)](2026-12-28-corpus-64-specs-wpt-png-oracle-diff.md)**  
  `v0.3.0`: expanded core SSOT from `41` to **`64` specifications** (`+23` CSS specs, `202,956` slots, `21,423` WPT links, `8,799` MDN entries), built content-addressed `wpt_previews.db` (`22,203` tests / `18,694` ref PNGs, `62.9%` dedup savings → `119.3 MB`), and published the full unmodified `C2–C8` CSS engine stress-test diff (`12,325` vs `21,352` cases across `62` suites).

* **[2026-12-25 — Grand Cleanup (`4.17 GB → 952 MB`) & Why Git Is Not a Material CDN](2026-12-25-grand-cleanup-git-is-not-a-cdn.md)**  
  `v0.2.0`: replaced unpacked WPT/WebRef Git working trees with deterministic streaming `.tar.gz` snapshots (`1 FULL` + SHA-256 pointers), automated all external bundles (`fetch_external_bundles.py`), added direct 0-regex MDN evidence indexing (`3,847 → 7,170` rows across `39/41` specs), and cut active workspace size by `-77.1%`.

* **[2026-12-20 — `v0.1.0` Initial Public Release](2026-12-20-v0.1.0.md)**  
  First public Open Source release: `41`-spec modular SQLite SSOT (`58` RO DBs), `12 / 13` `w3c/webref` curated structural audits, `99.38%` `orig_hash` drift survival proof, and the HTML5 §13.2 0-regex executable slice (`100.00%` L1/L2, `99.19%` L3, `0` triple-oracle divergences against `Chrome/159`).
