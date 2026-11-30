# AIDIR audit follow-up

Status: in_progress

## Scope and requirements

Findings against aidir `2b634c8` and its aiset pin `8876041`. Keep stored
configuration, task history, public protocols and approved permission semantics
intact. This is a host proposal, not authorization to modify the separate aiset
repository or the protected specifications.

## Implementation plan and acceptance

- [x] **Resolved — aiset tree confidentiality.** In `8876041` an authenticated
  read-only account could receive a hidden field through its parent aggregate.
  Corrected upstream and verified with aidir pinned to `fbee278`: the
  [Python tree](aiset/tests/test_tree_and_operations.py) and
  [HTTP](aiset/tests/test_http.py) projection cases passed for restricted
  and authorized reads, including mixed objects, arrays and unions. The
  [host regression](test_config_descriptor.py) and assistant confirm that
  public siblings remain readable without disclosing stored or resolved
  secrets. All 846 host tests passed with the shipped examples. The temporary
  deployment restriction is lifted for installations running the fixed pin.

- [x] **Resolved — datastore migration consistency.**
  In [`_copy_key`](core/migrate_datastore.py), `RPUSH` appends to existing lists
  and hashes/sets are merged. A repeated `SCAN` key or rerun can duplicate or
  retain data. A split terminal body does not inherit the metadata TTL.
  [`TaskStore.load`](core/task_store.py) tolerates an unreadable or damaged body
  for display; a migration using that read can write an empty body as valid.
  Keep the source offline to writers, back it up and use an empty destination.
  Implement strict migration reads and per-key replacement with matched expiry.
  **Accept:** repeat a copy with duplicate scan entries, expiring keys, existing
  destination data and a damaged source body; compare values, cardinalities and
  TTLs, or fail explicitly without replacing a good destination task.
  **Verified:** strict source reads, atomic replacement, SCAN deduplication and
  matching task/body expiry are covered by regression tests.

- [x] **Resolved — bounded and guarded terminal-task conversion.**
  In [`offload_terminal_task_bodies`](core/task_store.py), skipped
  keys do not consume the work budget; a five-task pass inspected all 120
  already-converted tasks in a fake datastore. Stopping inside a `SCAN` page
  can also drop the remainder of that page. Cron reads the hash then writes it
  back without checking for an intervening deletion or retry; the blob/metadata
  pipeline is nontransactional. `tasks.body_storage: false` currently discards
  bodies rather than preserving them inline. The owner confirmed that discard
  remains an intentional setting: this installation keeps storage enabled, so
  terminal bodies are retained in Dragonfly's SSD tier instead of RAM.
  **Accept:** bounded scan and
  read work even with no eligible keys; eventual coverage when a page exceeds
  the budget; concurrent retry/deletion cannot be undone. Test both configured
  storage modes on an old inline task and a newly completed one.
  **Verified:** skipped keys consume the budget, page remainders persist across
  passes, terminal writes are transactional and stale deletion/retry snapshots
  cannot be committed.

- [x] **Resolved — usage totals use the available aggregate coverage.**
  [`UsageStore._table_for_range`](core/usage_store.py) chooses exactly one
  aggregate table by duration, while `rollup` populates daily rows only for
  finished days. With one new synthetic call, the 24-hour total was **1** and
  the encompassing seven-day total was **0**. Query non-overlapping hourly,
  daily and monthly buckets as available. Make total series count concrete
  calls once, not again via smart-alias rows. **Accept:** summary, model rows
  and series agree across day/month boundaries before and after rollup; test
  non-UTC calendar boundaries and partial first/last buckets.
  **Verified:** hybrid hourly/daily/monthly selection replaces overlapping
  children and total series count concrete calls only.

- [x] **Resolved — saved and applied settings are separate generations.**
  [`_on_after_save` and `refresh`](core/settings/runtime.py) publish effective
  values before [`Core.reload_config`](core/app.py) compares old and new
  settings. A saved listener change can therefore appear not to need a restart.
  A later invalid worker document can leave a partly refreshed cache; an
  installed aiset can also take precedence over the intended checkout in
  [the import bootstrap](core/settings/aiset_path.py). Define a last-applied
  snapshot independent of the editor cache and make library selection
  deterministic while retaining the documented installed-only mode.
  **Accept:** an editor write followed by reload still names the structural
  section; failed validation publishes no partial generation; a successful
  reload updates workers without losing resource reservations. Test a stale
  installed package alongside the pin and a venv-only deployment.
  **Verified:** refresh publishes atomically, reload compares with the last
  applied snapshot, and a valid checkout wins while installed-only deployment
  remains supported.

- [ ] **Documentation consolidation needs the owner.** Historical amendments
  in [SPEC_.md](SPEC_.md) mix implementation history and requirements and
  predate the current `Affected / Approval / State / Change` format. A link
  in the tracked protected baseline still uses the old case of `DOCUMENTS.md`;
  the closed [first update](proposal_update1.md) retains the historical
  `SPEC_NEW.md` name. Preserve the originals and do not infer missing approval
  records. **Accept:** during authorized consolidation, map every amendment
  to its affected provision, preserve the underlying decision and verify
  references on a case-sensitive filesystem. No closed proposal needs rewriting.

Verification: the focused proposal suite passed 127 tests; the complete host
suite passed 862 tests. The documentation-consolidation item remains owner-only.
