# Pyrsisto backend review

The December 2026 review used the 110-test suite and [seven independent behavior checks](review_backend.py) on temporary databases. The normal suite passed on patched SQLite 3.55.0 and Python 3.11. The review checks exposed seven additional cases. All seven cases now have a tested resolution or explicit cleanup. This is a focused code review and does not establish production readiness or physical power-loss safety.

## Corrected behavior

| Finding | Result | Regression check |
|---|---|---|
| A generator could edit a persistent list during `extend`, leaving its body and ownership index different | The outer edit now fails and rolls back. Integrity checks compare every stored reference with the index. | `test_list_generator_cannot_overwrite_reentrant_edit`, `test_integrity_check_detects_reference_disagreement` |
| A saved worker proxy could follow a shifted list path to another object | Worker proxies carry the node ID observed at lookup. The service checks it before subsequent operations. | `test_worker_saved_item_does_not_follow_shift` |
| `pop()` could return a proxy whose owned node had just been deleted | Popping an owned child with no other blocking condition now raises `ValueError`. Existing deletion safeguards remain in force for linked subtrees. | `test_owned_pop_does_not_return_deleted_object` |
| A local read-only stored method could read different committed versions within one call | The method now holds a read transaction for its duration. | `test_readonly_method_uses_one_snapshot` |
| Equal aware datetimes in different zones occupied different mapping keys | Datetime keys normalize to UTC before slot encoding. | `test_equal_aware_datetime_keys_share_slot` |
| A worker could silently merge integer and string JSON keys | Worker messages reject non-string mapping keys before serialization. The enclosing transaction rolls back. | `test_worker_rejects_nonstring_json_keys` |

## Factory allocation and orphan cleanup

Calling a local factory method allocates a node immediately. If a following assignment fails outside an enclosing transaction, the unattached node remains. `Storage.collect_orphans()` previews unreachable nodes and `Storage.collect_orphans(dry_run=False)` removes them in one transaction. It preserves nodes reachable from the root and live local handles. The [factory allocation guidance](TYPES.md#factory-allocation-and-failed-assignments) explains when to use it. The collector is deliberately explicit because a detached graph may be under construction. Close other Storage connections before cleanup, since their live handles are not visible to the collector. The regression tests cover a failed assignment, a detached graph and reopening. An automatic lifecycle remains an open design choice.

## Other limits to address before deployment

- Dedicated workers execute reviewed Python with the service account's OS privileges. They are not a sandbox. Keep approvals separate from the stored source.
- The service accepts only a JSON subset of local Python values. The worker now rejects non-string mapping keys instead of silently altering them.
- Power-loss tests have used simulation. A disposable host and an independent durable acknowledgment log are needed to validate the actual storage device.
- The reference integrity pass loads the expected and actual relationships into memory. Measure this on larger databases before using it as a frequent health check.
- Older persisted datetime keys are not rewritten by this code change. If such keys exist, plan a migration with collision handling before relying on normalized equality.
