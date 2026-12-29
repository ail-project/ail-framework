# AIL audit validation for SkillAegis

The audit stream can support exercises that score explicit actions such as creating a tracker, running a search or linking an object to an investigation. Exercises that depend on a background result need an independent status check. The first gaps to address are tracker matches and retro-hunt completion.

## Exercise validation

These checks use the [registered REST routes](../var/www/blueprints/api_rest.py) and the [audit policy](../update/ail-audit.md#policy). Match the participant, AIL instance, exercise time window and target ID before awarding credit.

| Objective | Evidence available today | Limit or work needed |
| --- | --- | --- |
| Search for a term or create a specific detection rule | `search / query` or `tracker / create` and `edit` events | Use analyst level 2 for the query, expression or custom rule text. Only changed fields appear on edits. |
| Open an object | `object / view` with the global ID and endpoint | Enable navigation separately. A repeated page load can produce another view. |
| Tag an object | `object / add_tags`, `confirm_tag` and `remove_tag` | At level 2, check `new.tags` for newly added tags and `old.tags` for removals. A bulk correlation event gives the starting object and count. It cannot prove the tag was applied to a particular neighbour. |
| Add an object to an investigation | `investigation / add_object` and `GET /api/v1/investigation/<uuid>` | The API returns current object membership subject to the investigation's access rules. Use the event for attribution. |
| Export an investigation to MISP | `investigation / export` with `data.format = misp` | A JSON download has a different format. Verification of the resulting event in MISP requires a separate check. |
| Change an object's language or save a translation | `object / edit_language` records the change. `object / translate` identifies the object and both languages. | A PDF translation request includes `data.task_uuid` and confirms queueing only. The stream excludes translated text. |
| Find an existing object | `GET /api/v1/object?gid=<gid>` | Metadata varies by object type. Existence alone does not identify a tracker or hunt that found it. |
| Match a specific object with a tracker | Manual link changes have `add_object` and `remove_object` events | **Missing** REST lookup by tracker UUID and object global ID. Check tracker access first. Manual and automatic additions share membership, so membership alone cannot establish an automatic match. |
| Complete a retro hunt with the expected result | Creation, pause and resume events identify the task | **Missing** REST lookup for state, progress, match count and optional global ID membership. The library already exposes these values in [Tracker.py](../bin/lib/Tracker.py). |
| Complete a crawl | `GET /api/v1/crawler/captures` and `GET /api/v1/crawler/stats` | Active captures and aggregate counts cannot verify the final result of a particular task. A finished task lookup would need a retained outcome. Batch submissions lack individual task IDs in the audit event. |
| Submit text, an image, a PDF or a dataset | `submission / create` gives the private receipt UUID and type. For datasets, match `data.object_gid`, `data.new_dataset`, file count and optional parent entry. | The event confirms queue acceptance. Only top-level uploads count toward `data.count`. |
| Finish processing a submission | The owner and administrators can use the web session route `GET /submit/status?submission=<uuid>`. [submissions.status and submissions.result](../bin/lib/submissions.py) check access to the private receipt. | **Missing** REST lookup for completion and resulting object IDs. Preserve the receipt access checks when adding a lookup for SkillAegis. |

Use the existing object access checks for future lookups. Keep responses limited to the requested status. Do not return credentials, rule text, browser sessions or full object contents for a status check. The three audit history endpoints remain admin-only. No new endpoints or storage keys were added during validation.

## Coverage and privacy

- Reviewed authentication, user and organisation changes, settings, synchronisation, forum and crawler controls, trackers, retro hunts, investigations, object tags, submissions, exports, search, navigation and audit access. Tests exercise representative successes, denials, invalid input and unchanged edits. External services use test doubles where needed.
- Forum thread edits and recrawl requests record the thread global ID. Cookiejar actions identify the jar by UUID. User-level cookiejar actions follow `analyst_activity`. Administrator JSON import and export remain administration events.
- Submit tests cover validation and queue failures, receipt access, archive processing, retries, status polling and imports into existing datasets. Manual inventory searches, metadata edits and entry removals use the dataset global ID. Deleting the dataset is an administration action.
- Role checks record `endpoint / access_denied`. A separate test checks that permission denials for an individual investigation, cookiejar, tracker or dataset produce no such event.
- Language tests cover edits to objects, chat messages and forum posts, preferred language changes, validation failures, unchanged saves, PDF task requests and manual deletion. Worker completion, automatic language detection and migration stay silent. A manual Markdown extraction records the PDF and extracted item global IDs under administration.
- Domain explorer and participant searches record a query event only with a nonempty search. Level 1 omits the terms and filter values. Level 2 includes them. Blank explorer pages can still record a view when navigation is enabled.
- The forbidden field list applies recursively on storage and retrieval. Tests check credentials, archive passwords, backup codes, browser storage, headers and webhooks. Unstructured `data`, `old` or `new` fields are rejected. Free text and global IDs can still contain sensitive information.
- Background tracker matches, retro-hunt progress and completion and status polling generate no analyst events. Existing search logs operate independently. Analyst activity, navigation and ZeroMQ stay off by default.

## Retention and delivery

With zero retention days, an append preserved an old entry. With positive retention, an append removed entries before the cutoff and kept both sequence numbers on the cutoff millisecond. Replay flagged a cursor missing deleted events with `truncated` and continued at the first retained entry.

Replay tests also covered invalid UTF-8, missing fields, malformed JSON and invalid event structures. A page containing only unreadable entries returned `skipped_ids` and advanced the cursor. The viewer continued in both directions. Flask and publisher tests checked that `logs/flask.log` contained the affected IDs at error level and omitted the damaged contents.

The loopback ZeroMQ test stopped the publisher, wrote two actions, restarted it and received a new action. Replaying from the last saved ID through the audit API reader recovered both missed actions and the overlapping live event. Separate tests exercised the authenticated HTTP endpoint and a simulated temporary Kvrocks read failure.

SkillAegis should deduplicate by `(ail_uuid, id)` and periodically reconcile with the [admin API](api.md#audit-log). A gap between numeric IDs alone does not indicate loss. A malformed entry is skipped by the live publisher. The HTTP reader returns an error on an unreadable page, so keep the previous cursor and flag the failure. A failed audit write cannot be recovered from the stream.

## Performance check

One local run used Python 3.12.14 and Kvrocks 2.17.0, one worker, a Unix socket and 257-byte synthetic tracker edit payloads. Each read figure is the median of 11 calls. Measurements include library decoding and filtering. They exclude HTTP, browser rendering, concurrent users and access-log writes. Larger snapshots and remote storage can increase latency.

| Retained events | Newest 50 events | 5,000 examined, no matches | Replay 1,000 from the middle |
| ---: | ---: | ---: | ---: |
| 10,000 | 4.43 ms | 165.01 ms | 26.26 ms |
| 100,000 | 3.46 ms | 159.32 ms | 27.07 ms |

At 100,000 retained events, the median of 1,000 single appends was 0.17 ms with the instance and organisation IDs supplied and indefinite retention. The no-match search stopped at the manual continuation limit in both runs. These results support keeping the current limit for the initial integration.

Run the suite and optional benchmark from the repository root in an active AIL environment with Kvrocks and Valkey or Redis installed. The tests create disposable databases. The benchmark checks the returned IDs and limits without imposing timing thresholds on CI.

```sh
python3 -m unittest -v tests.test_ail_audit
python3 -m unittest -v tests.test_ail_audit.AuditStreamTest.benchmark_large_stream
```
