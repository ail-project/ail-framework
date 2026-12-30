# AIL audit stream

## Install or upgrade

1. With the AIL virtual environment active, run `python3 "$AIL_BIN/Update-conf.py"`. Normal startup also runs this step. It adds missing settings in `[Audit]`, `[Kvrocks_Audit]`, `[Audit_ZMQ]` and `[Flask]` to `configs/core.cfg`.
2. The bundled `configs/6383.conf` defines the `audit` namespace. If you maintain a separate Kvrocks configuration, add `namespace.audit <token>` and use the same token for `[Kvrocks_Audit]`'s `password`. Use the host and port of your Kvrocks server.
3. Restart Kvrocks with the updated configuration, then restart AIL to load the settings. The first accepted write creates `audit:events` in the audit namespace. No migration of existing logs is required.

Authentication and administration actions write to the stream by default. Analyst activity, navigation and ZeroMQ publishing each require opt-in. Existing search and access logs continue independently.

See the [audit validation results and SkillAegis API coverage](../doc/ail-audit-validation.md) for tested behaviour, performance measurements and remaining training requirements.

## Client IP addresses

Every new web and API audit event includes the client's IPv4 or IPv6 address in `ip`. The same value reaches ZeroMQ. By default AIL uses the original connection address, even when the request includes forwarding headers. For a direct connection, leave `trusted_proxies` empty.

If AIL runs behind a reverse proxy, list the addresses of the proxies you control under `[Flask]` in `configs/core.cfg` and restart the web application. If you previously set `trusted_proxies` under `[Audit]`, move its value to `[Flask]` before restarting. For example, a local proxy connecting over IPv4 or IPv6 loopback can use the following setting.

```ini
[Flask]
trusted_proxies = 127.0.0.1, ::1
```

The list accepts individual addresses and CIDR networks. Only include addresses dedicated to trusted proxies. Each proxy must overwrite `X-Forwarded-For` with its client's address or append that address to the right. AIL starts with the connection address and follows the header from right to left while the current hop is trusted. It stops at the first untrusted address or malformed entry and records the last verified address. It never saves the header itself.

Local CLI actions and library calls outside a request use `127.0.0.1` unless the caller supplies an IP. A web request with a missing or invalid connection address uses `0.0.0.0` (unknown). These rules apply only to audit events. Existing entries retain their original values.

## Recorded actions

The `authentication` switch covers these events.

| Model | Actions | Details |
| --- | --- | --- |
| `user` | `login`, `logout` | A login is recorded once the session opens. `data.2fa` indicates whether a second factor was verified. |
| `user` | `login_failed` | A fixed `data.reason` describes a failed password, lockout, disabled account, invalid ACL, missing or expired challenge, invalid OTP or rejected API credential. The attempted web account goes in `model_id` when available. The actor is omitted. |
| `endpoint` | `access_denied` | Authenticated user rejected by a web or API role check. The target is the Flask endpoint name and `data.required_role` gives the required role. Permission checks on individual investigations, cookiejars, trackers, retro hunts and datasets do not generate this event. |
| `user` | `setup_2fa`, `enable_2fa`, `disable_2fa`, `reset_2fa`, `view_hotp` | Self-service second-factor changes and display of backup codes. Setup completion and the resulting login are separate actions. |
| `user` | `change_password`, `regenerate_api_key` | Self-service password changes and API key rotation. |

The `administration` switch covers these changes.

| Area | Actions |
| --- | --- |
| Users | `create`, `edit`, `delete`, `enable`, `disable`, `force_logout`, `force_logout_all`, `regenerate_api_key`, `enable_2fa`, `disable_2fa`, `reset_2fa`, `purge_failed_login`, `purge_otp_timeout` |
| Organisations | `create`, `edit`, `delete` |
| Datasets | An administrator deleting a dataset records `object / delete` with the dataset global ID, even at analyst level 0. |
| PDFs | Manual Markdown extraction records `object / extract_markdown` after the extracted item is queued. The PDF global ID goes in `model_id` and the item global ID in `data.object_gid`. Automatic extraction is excluded. |
| Local recovery | `reset_password` on an existing default administrator via the CLI. The target is recorded without assuming an AIL identity for the operator. |
| Settings | Changes to MISP modules, Meilisearch indexing and tasks, passive DNS and SSH, MISP, FlowIntel and Rulezet connections |
| Synchronisation and tags | AIL server and sync queue changes, client controls, taxonomy and galaxy settings, automatic forwarding configuration |
| Crawler and monitoring | Manual changes to limits, filters, Lacus, blacklist and schedules, capture management, administrator cookiejar import/export, forum crawler configuration, accounts, queues, thread URL edits and recrawl requests, chat monitoring decisions |

The stream records successful administration operations. For user and organisation edits it compares persisted state, skips unchanged values, and captures the actor's organisation before the change. A password-only user edit records `data.password_reset` and `data.api_key_rotated` even when the visible profile is unchanged. For example, an administrator changing another user's role produces the following fields within the event.

```json
{
  "user_id": "admin@example.org",
  "model": "user",
  "model_id": "analyst@example.org",
  "action": "edit",
  "data": {"changed_fields": ["role"]},
  "old": {"role": "read_only"},
  "new": {"role": "user"}
}
```

Successful token validation on its own produces no event. This keeps API polling out of the audit stream. A supported administrative write through the API records the authenticated actor and `request_type = api`. Automatic account bootstrap, session cleanup, last-seen updates and background jobs are excluded.

## Analyst activity

Set `analyst_activity` under `[Audit]` and restart AIL to change the level. Use level 2 for an exercise that needs to check what the analyst searched for or how a detection rule changed.

| Model | Recorded actions |
| --- | --- |
| `tracker` | Create, edit, delete, enable, disable, pause, resume, manual match additions and removals, match status changes and Markdown export |
| `retro_hunt` | Create, edit, delete, pause, resume, manual match removal, match status changes and Markdown export |
| `investigation` | Create, edit, delete, object links and comments, object removals and ZIP, JSON or MISP exports |
| `object` | Add, remove and confirm tags, tag or delete correlations, download items, decoded files, domain captures and chat messages, send to TheHive or VirusTotal, change an object's language, save a translation or request PDF translation |
| `translation_task` | Manually delete a pending PDF translation task |
| `user` | Change the signed-in user's preferred language |
| `search` | Full text, tags, domain names, languages, domain explorer, date and vanity searches, chat participants, mail, Google tracking IDs, passive SSH, image similarity, CVEs, decoded IDs, cookie names and subtype lookups |
| `cookiejar` | Create, edit, delete, add, edit or remove cookies, import browser cookies or Lacus storage, remove local storage. Only the jar UUID identifies the target. |
| `submission` | Queue text, images, PDFs and dataset imports through Submit, or import Lookyloo archives through the crawler |
| `crawler_task`, `interactive_capture`, `chat_monitoring_request` | Crawl requests and schedules, interactive capture start, finish and cancellation, and chat monitoring requests |
| `misp_export` | Export a set of objects to MISP or JSON |

The actor comes from the authenticated account. A tracker, retro-hunt or investigation uses its UUID as `model_id`. When the action affects one of its objects, `data.object_gid` identifies that object. Direct object actions use the AIL global ID as `model_id`. Bulk correlation tagging identifies the starting object and the number of selected objects. A batch crawl records the number of targets and omits the individual task ID.

Direct tag actions report only the tags changed by the request. For `add_tags` and `confirm_tag`, `new.count` is the number of tags added. For `remove_tag`, `old.count` is the number removed. Level 2 includes the corresponding values in `new.tags` or `old.tags`. Confirming an automatic detection records the newly added analyst detection tag. A request that changes no tags produces no tag event.

For trackers, manual `add_object` and `remove_object` events record changes to `linked`. Adding another match date for an existing link updates the match history without generating another event. Enabling, disabling, pausing or resuming a tracker produces an event only when `enabled` or `paused` changes.

For retro-hunts, `pause` records a change from `pending` or `running` to `paused`. A successful `resume` records `paused` to `pending`, even if a worker starts the task immediately. Only the committed change produces an event. Rejected requests and automatic worker transitions produce none.

For investigations, `add_object` and `remove_object` include `old.linked` and `new.linked` when membership changes. Updating a comment on an existing link also uses `add_object` and omits `linked`. Level 1 lists `comment` in `data.changed_fields` when it changes. Level 2 includes the previous and new comment values. Submitting an empty comment leaves the existing comment intact.

Create and delete events capture the permitted initial or final state. Edits compare saved values and skip unchanged snapshots. A custom YARA rule can change without a filename change, so the comparison includes the rule text. The following fields show an analyst marking a tracker match as done at level 1.

```json
{
  "model": "tracker",
  "model_id": "636cb20b-8917-4a14-882b-5280d7b867d0",
  "action": "object_status",
  "data": {"object_gid": "mail::case@example.org", "changed_fields": ["status"]},
  "old": {"status": "unread"},
  "new": {"status": "done"}
}
```

Search events record `data.scope` and the result count when available. Only level 2 includes `data.query` and `data.filters`. Image searches use the perceptual hash. AIL records explicit API image searches and crawler submissions with `request_type = api`. Automatic matches, worker state transitions, feeder imports, routine page views and status polling produce no analyst events. Use the existing APIs for current status.

### Languages and translations

Analyst levels 1 and 2 record language codes and identifiers. Neither level records translated text or extracted Markdown.

| Action | Recorded details |
| --- | --- |
| `object / edit_language` | The object global ID and the previous and new `language` values |
| `object / translate` | The object global ID, `data.source_language` and `data.target_language`. A PDF translation request also includes `data.task_uuid`. |
| `translation_task / delete` | The task UUID in `model_id`, the PDF global ID in `data.object_gid` and both language codes |
| `user / edit_preferred_language` | The user ID and the previous and new `preferred_language` values after language tag normalization |

Saving both a language change and a translation in the same form produces two events. Repeating unchanged values produces none. This applies to the object, chat message and forum post editors. A PDF translation request confirms that AIL queued the task. Automatic translation, detection, progress polling, task replacement and worker cleanup produce no additional events.

### Submissions and datasets

At analyst levels 1 and 2, Submit records one `submission / create` event after the queue accepts the job. The private receipt UUID goes in `model_id`. Use the receipt to check whether processing succeeded. Rejected forms, failed queue writes, worker retries, imported entries and status polling produce no submission events.

| Field | Meaning |
| --- | --- |
| `data.type` | `text` for pasted text or an uploaded text file, `image`, `pdf` or `dataset` |
| `data.object_gid` | Dataset global ID, or the global ID of an image or PDF already known when queued |
| `data.count` | Number of top-level files in a dataset submission, before expanding archives |
| `data.new_dataset` | Whether the analyst requested a new dataset |
| `data.parent_uuid` | Selected parent entry for an import below the dataset root |

Submission events omit pasted text, file contents, filenames, receipt and dataset names, archive passwords and CSRF tokens at both levels. Administrators can follow the receipt UUID from the audit viewer. The owner and administrators can check progress in the web application at `/submit/status?submission=<uuid>`.

The crawler's separate Lookyloo import records `submission / create` with `data.type = lookyloo_archive` on success. It has no Submit receipt UUID.

Manual dataset actions use `dataset::<uuid>` as the object global ID. Metadata edits record `object / edit` with changed field names at level 1 and the changed name or description values at level 2. Removing an entry records `object / remove_entry` with `data.entry_uuid`. A nonempty inventory search records `search / query` with scope `dataset` and `data.object_gid` on the first page. The usual search policy applies.

## Navigation

Set `navigation = True` under `[Audit]` in `configs/core.cfg` and restart the web application to record authenticated page views. The default is `False`. Navigation works with any `analyst_activity` level, including 0. The global `enabled` switch applies to both.

Each successful page view adds one `view` event to `audit:events`. Following a redirect records the destination page. Opening the same page again records a new view.

| Page | `model` | `model_id` |
| --- | --- | --- |
| Dashboards, lists, search pages, settings and other general pages | `endpoint` | Flask endpoint name |
| AIL object details, correlation and relationship graphs | `object` | Global ID in the form `type:subtype:id` |
| Tracker, retro-hunt and investigation details | `tracker`, `retro_hunt`, `investigation` | Target UUID |
| Chat service instance | `chat_instance` | Instance UUID |
| Submission receipt | `submission` | Private receipt UUID |
| Dataset inventory, submission history and edit or confirmation pages | `object` | Dataset global ID |

For a specific target, `data.endpoint` identifies the page. For example, viewing the relationship graph for a username produces these fields.

```json
{
  "model": "object",
  "model_id": "username:telegram:sample",
  "action": "view",
  "data": {"endpoint": "correlation.show_relationship"}
}
```

Navigation records rendered HTML pages returned with HTTP 200 on GET, plus the domain lookup form that displays its result directly on POST. It skips authentication pages, backup codes, previews, errors, downloads, static files, API calls and background requests identified by browser headers. On the receipt and dataset list pages, AIL uses Fetch Metadata to skip automatic reloads after processing. Without these headers a reload can look the same as a manual visit.

Navigation never records the request URL, referrer, query string or rendered contents. Global IDs can themselves contain sensitive data. When analyst activity is also enabled, a search can generate a separate `query` event. Only that event can contain the search terms at level 2.

For a new detail page, supply `audit_target=('object', obj.get_global_id())` or the appropriate model and UUID to Flask's `render_template`. The web application records the target after checking the final response. General pages use the endpoint name automatically.

## Policy

The global switch is `enabled`. Authentication and administration are enabled by default. Explicit audit log access belongs to administration. Navigation is independent and disabled by default.

| `analyst_activity` | Analyst events |
| --- | --- |
| 0 (default) | Disabled |
| 1 | IDs, action metadata, changed field names and state changes such as sharing level and match status |
| 2 | Also includes search queries, filters, tracker expressions, custom rules, tags, names, descriptions and comments |

AIL global IDs may contain sensitive values at either active level. Restrict access to the namespace. The recursive forbidden field list removes credentials, recovery codes, browser storage, notification email lists and webhooks from named fields on write and read. The submission and crawler hooks omit file contents, text submissions, target URLs and cookies. Free text such as queries and comments may contain secrets. The audit level only governs the new stream. The separate search logs retain their existing behaviour.

`retention_days = 0` keeps events indefinitely. Positive values trim the stream on each append using `XADD MINID`, based on the time in the stream ID. An idle stream is trimmed on its next write. Reducing retention can permanently remove older entries.

## Audit log viewer

Sign in as an administrator and open **Settings → Audit Logs** (`/settings/audit`). The page uses the existing AIL web session. It shows the newest events first, up to 50 at a time. Select a row to inspect metadata, previous and new values, additional data and the redacted JSON. Links in the table open the corresponding users and targets where available.

**Configuration** shows the read-only settings loaded by the web application. The ZeroMQ setting indicates whether publishing is configured. It does not check the publisher process or subscriber connections.

### Filtering and pagination

- Search by user, model, action and request type. **More filters** includes organisation UUID, IP address, model ID, object global ID and a UTC date range. Choose an organisation by name from the suggestions or enter its UUID. You can enter a historical user ID or UUID even if the account or organisation has since been deleted.
- All supplied filters must match exactly. An object global ID matches direct object events and related events carrying `data.object_gid`. Date ranges use Kvrocks stream time and include both selected minutes. Blank dates cover the full retained history.
- Each request examines up to 5,000 events. A page may contain few or no matches before this limit is reached. Use **Continue searching older events** to resume after the last examined entry. AIL waits for this click before reading the next batch.
- **Older events** and **Newer events** keep the original filters and upper stream ID. **Refresh** starts a fresh read using the form values. **Clear filters** returns to the latest unfiltered events.

When administration logging is enabled, opening the viewer records `audit_log / list`, applying filters records `audit_log / search`, and opening an event records `audit_log / view`. Searches record filter names and the first page's result count. Filter values stay out of URLs and search audit records. Paging generates no additional search or navigation records. These filters are available only in the web interface.

### Unreadable entries

The viewer skips unreadable entries and displays the number skipped. Each skipped entry counts toward the 5,000-entry limit. The API lists skipped stream IDs in `skipped_ids`. Directly requesting an unreadable event returns HTTP 500. The viewer, API and ZeroMQ publisher log the affected stream ID at `ERROR` level in `logs/flask.log`. They omit the payload and decoder message. The entry remains in Kvrocks under the normal retention policy. Reading it again can produce another error line.

## Audit API

Administrators can [read events, look up an event by ID and inspect stream statistics](../doc/api.md#audit-log) using their existing API key. These endpoints require no additional configuration. The admin key grants other administrative privileges too. Keep it separate from ZeroMQ subscribers that only need live events.

When administration logging is enabled, successful single-event reads append `audit_log / view` with the requested stream ID in `model_id`. Batch reads append `audit_log / list` with the first and last returned IDs and result count. Access records go to the same stream after reading the page. Statistics, empty polls and pages containing only prior `audit_log / list` records generate no further entries, so a reader can reach the end of the stream.

Disabling audit writes leaves retained events readable by administrators. If global or administration logging is disabled, successful reads produce no access record.

## ZeroMQ publisher

The `AuditPublisher` process reads new entries from `audit:events`. It runs separately from Flask and the ZMQ importer. A publisher or subscriber outage leaves audit writes to Kvrocks unaffected.

To enable the publisher, keep `enabled = True` under `[Audit]` and set the following values in `configs/core.cfg`.

```ini
[Audit_ZMQ]
enabled = True
bind = tcp://127.0.0.1:5557
```

**Keep the loopback binding on a trusted host.** The socket provides neither authentication nor encryption. Anyone who can reach it can receive every published event, including object IDs and any detailed analyst data you enable. For a remote subscriber, use a protected connection such as an SSH tunnel.

Restart the AIL scripts after changing the settings. `bin/LAUNCH.sh` starts the publisher in the `AuditPublisher` window of `Script_AIL`. If either switch is off, the process exits without opening a socket. For a standalone run with the AIL environment active, use `python3 "$AIL_BIN/core/AuditPublisher.py"`. Run only one publisher per bind address.

Each message is one UTF-8 frame containing the topic `ail_json_audit`, one ASCII space and one JSON object. The object has the same fields as `audit.read_events()`, including the Kvrocks stream ID in `id`. Split only at the first space. A subscriber can inspect the event identifiers with this example.

```python
import json
import zmq

with zmq.Context() as context, context.socket(zmq.SUB) as subscriber:
    subscriber.setsockopt_string(zmq.SUBSCRIBE, 'ail_json_audit ')
    subscriber.connect('tcp://127.0.0.1:5557')
    while True:
        topic, payload = subscriber.recv_string().split(' ', 1)
        event = json.loads(payload)
        print(event['ail_uuid'], event['id'], event['model'], event['action'])
```

Once the subscriber connects, perform an enabled action such as a web login. SkillAegis can use the same frame parsing as its MISP subscriber. It needs a handler for `ail_json_audit` and the AIL event fields.

### Delivery and recovery

- On each start the publisher reads the current tail once and publishes subsequent entries in stream order. It keeps its cursor in memory across idle reads and temporary Kvrocks failures. It skips malformed entries and logs their stream IDs without their contents.
- ZeroMQ PUB/SUB is best effort. Subscribers can miss messages while connecting, disconnected or falling behind. Restarting the publisher skips events written during downtime.
- For recovery, keep the last processed ID per `ail_uuid`. An administrator can call `GET /api/v1/audit/events?after=<last_id>` or a local reader can use `audit.read_events(after_id=last_id)` in batches while the events are retained. Deduplicate overlapping live and recovered events by `(ail_uuid, id)`. Stream IDs are ordered but can have gaps.
- Keep the replay cursor separate from the newest live ID. Subscribe before replay, advance the replay cursor only after successfully processing a page and reconcile periodically, since a subscriber can miss a message without disconnecting. Report incomplete history to the instructor if `truncated` is true or `skipped_ids` is present. Save `next_cursor` even when every entry on the page was skipped.

## Python interface

Use `from lib import ail_audit as audit` in the AIL environment. Only submit explicit user actions. Check `audit.is_enabled('analyst')` before collecting optional snapshots. Valid categories are `authentication`, `administration`, `analyst` and `navigation`.

```python
audit.log('authentication', user_id, 'user', 'login')
audit.log('administration', user_id, 'user', 'disable', target_user_id)
audit.log('analyst', user_id, 'tracker', 'edit', tracker_uuid, old=before, new=after)
audit.search(user_id, 'fulltext', query, count=count)
audit.log('navigation', user_id, 'object', 'view', obj.get_global_id(), data={'endpoint': 'correlation.show_correlation'})
```

Pass the actor as `user_id` and the target as `model_id`. Supply `new` on creation, `old` on deletion and both for edits. Use dictionaries for `data`, `old` and `new`. The library drops unchanged fields when both snapshots are available. Flask callers inherit the request IP automatically. A valid explicit `ip` overrides it, so only pass a value from a trusted source. Callers can also specify `request_type` (`web`, `api` or `cli`) and `org_uuid`.

For an edit, wrap the authorised mutation in `with audit.change('analyst', user_id, 'tracker', 'edit', tracker_uuid, tracker.get_audit_state):`. Pass the bound method so the library can skip snapshot reads when disabled. After a successful creation with a generated UUID, call `audit.analyst_created(user_id, 'tracker', tracker)`.

`log()` returns the Kvrocks stream ID on success or `None` if skipped or unsuccessful. A failed write logs an error without its payload and leaves the caller's operation intact. Each stream entry holds one JSON string in the `event` field. Readers add `id` to the returned event. Use `(ail_uuid, id)` to identify a stored entry across instances.

- `get_events(start='-', end='+', count=100, reverse=False)` reads an inclusive range of stream IDs.
- `read_events(after_id='0-0', count=100)` returns a nonblocking batch strictly after the cursor.
- `count_events()` returns the stream length.

Both batch readers accept an optional `skipped_ids` list. Pass a fresh list for each call to collect unreadable IDs. To resume a forward read, use the greatest ID across processed and skipped entries, comparing both ID components as integers.

Run `python3 -m unittest tests.test_ail_audit` from the repository root. The stream and publisher tests use disposable Kvrocks storage. The publisher test connects a real ZeroMQ subscriber on loopback. The Flask scenarios run in a separate process with disposable Kvrocks and Valkey instances, using Redis if Valkey is unavailable. These integration tests skip when their executables are unavailable.
