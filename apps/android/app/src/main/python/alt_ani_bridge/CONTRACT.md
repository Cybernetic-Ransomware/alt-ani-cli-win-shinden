# Bridge contract 2.1 — reference

Decisions and reasons: [ADR-0006](../../../../../../../docs/adr/0006-mobile-client-contract.md).

## Calling

- `Bridge.create_engine(json, listener=None) -> json`, `Bridge.close_engine(json) -> json`,
  `Bridge.call(method, json) -> json`, `Bridge.cancel(op_id) -> bool`, `Bridge.shutdown(timeout=None) -> json`,
  `Bridge.register_platform_object(obj) -> json`, `Bridge.release_platform_object(handle) -> json`.
- Envelope: `{"ok": true, "data": …}` or `{"ok": false, "error": {code, kind, retryable, message, params}}`.
- Reserved request fields: `engine_id` (every method except `bridge_info` and `runtime_close` by `db_path`), `op_id`
  (optional; unique while running; makes the call cancellable), `contract` (optional; another major is refused).
- `cancel(op_id)` is true for a running operation. Any other id is remembered (`limits.early_cancels` ids, oldest
  dropped first, each for `limits.early_cancel_ttl_ms`): the next call with that `op_id` ends `cancelled` before its
  handler runs and spends it. This covers a cancel that overtakes its own call; an `op_id` once passed to `cancel` is
  not reused by the client. Since 2.1 (`capabilities.cancel_before_start`).
- Two kinds of ids are returned exactly as the client sent them, whatever they hold: `op_id` in the envelope of events
  and each `item_id` in the `results` and `not_attempted` of a batch. Use random values for `op_id` and only ids issued
  by the bridge for `item_id`; never put a URL, token or title in them, and leave them out of logs and bug reports.
  Error `message` and `params` do not repeat `op_id`, and hold an `item_id` only in its own format.
- A mutation is stopped by `cancel(op_id)`, a closed handle or a closed session only before its write; once written
  it reports its own outcome. A read whose episode session closes before the reply gets `session_closed`.
- A `session_id` passed with a series and an episode (`playback_prepare`, `watch_open_in_browser`,
  `queue_choose_source` through the job) must belong to that episode — same number, page and series — else
  `bad_request {field: session_id, problem: other_episode}`.
- Unknown fields are refused. Absent means the default; `null` means "none/unknown" and is accepted only where noted.
- Units: `_ms` milliseconds, `_bytes` bytes, times ISO-8601 UTC, heights in pixels, episode numbers finite numbers.
  `retry_after` (v1 XHR errors) is in seconds.
- Limits (`bridge_info.limits`): request 1 MiB, string 4096 characters, generic list 5000, `item_ids` 1000, episodes
  5000, `job_ids` 10000, `events_next.max` 500, `wait_ms` 30000, `early_cancels` 256, `early_cancel_ttl_ms` 60000. Exceeding one: `bad_request {field, problem:
  too_large, limit}`.

## Errors

`kind` is one of `invalid_input`, `not_found`, `conflict`, `no_match`, `waiting`, `cancelled`, `closed`,
`unavailable`, `access`, `storage`, `limit`, `internal`.

`message` is a fixed English text per `code`, completed only with checked values; it is for logs, never for a decision.
It carries no exception text, server text, path or request input.

`params` holds only the keys listed for the `code`, and each value must pass its own check:

- a number is finite and never a boolean; revisions, limits, counts and statuses are whole numbers;
- ids the bridge or the database issued (`engine_id`, `session_id`, `handle`, `job_id`, `item_id`, `playback_session`)
  are 32 lower-case hex digits; `online_id` and `series_id` are up to 19 decimal digits;
- `host` is a bare host name (no scheme, login, port, path or query);
- every other text is one of a closed set (`problem`, `expected`, `state`, `requested`, `reason`, `block`, …).

A key whose value fails is left out, so read every param as optional. Objects with a fixed shape keep their keys and
hold `null` instead: the params of `xhr_*`, the `online_id` and `host` of an `attempts` element and a job's
`interaction`. An attempt's `error` is never `null`: it is the class name of an engine error, and `"ShindenError"` when
the name is not one. An error whose `code`
is not one of these gets the code of its class (e.g. `storage`, `parse`) with no params, or `internal` for the bridge's
own errors. Successful data is not filtered: stream URLs, headers, titles and source names are exact.

| code | kind | params |
|---|---|---|
| `bad_request` | invalid_input | `field` (a path of documented request names and list positions; empty for the request itself), `problem` (`missing`, `null`, `wrong_type`, `unknown_field`, `unknown_value`, `out_of_range`, `too_large`, `not_finite`, `malformed_json`, `not_a_string`, `not_an_object`, `empty`, `not_in_listing`, `unknown_format`, `other_episode`, `no_playback_selection`, `invalid_criteria`, `invalid_preferences`, `unsupported_platform_object`, `wrong_platform_object`), `expected?`, `limit?`, `minimum?`, `numbers?` (the episode numbers of `not_in_listing`). For `unknown_field`, `field` is the object that holds the unknown key (`""`, `changes`, `plan.episodes.3`); the key itself is not returned |
| `unsupported_contract` | invalid_input | `requested?` (only a version number such as `3.0`), `supported` |
| `unknown_method` | invalid_input | none; the caller knows the name it sent |
| `unknown_engine`, `unknown_session`, `unknown_source`, `unknown_platform_object`, `state.unknown_job`, `state.unknown_item`, `state.unknown_episode` | not_found | the id, when it has the format of that id (`series_id`, `number` for an episode) |
| `state.conflict` | conflict | `expected`, `found` (+ `job_id` or `series_id`/`number`) |
| `state.invalid_transition`, `state.finalizing`, `state.locator_reserved`, `state.locator_in_use`, `operation_id_in_use`, `executor.busy`, `executor.closing`, `runtime.config_conflict {field}`, `runtime.closing`, `platform.in_use {handle, uses}`, `playback.not_open {playback_session}` | conflict | the ids, `state`, `requested`, `holder`, `status` of the record where known; `runtime.closing` has none |
| `criteria.no_match` | no_match | `reason`: `audio`, `subs`, `quality` |
| `network.cellular_consent_required`, `interaction.required {scope, host, online_id}` | waiting | |
| `cancelled` | cancelled | |
| `session_closed {session_id, closed_by}`, `engine_closed`, `stale_session` | closed | |
| `network.offline`, `transport_unavailable`, `timeout`, `network_error`, `http_status {status}`, `sources_exhausted {attempts[{online_id, host, error}]}`, `xhr_*` | unavailable | `retryable` set where a retry may help |
| `access_blocked {block}` | access | |
| `storage.*`, `storage.not_configured`, `history.unavailable` | storage | `errno?`, `backend?`, `reason?` (`api_level`, `api_level_unknown`) |
| `episode.reload_limit`, `episode.fresh_resolve_limit` | limit | |
| `internal` (message: exception type only), `history.newer_schema`, `history.backup_failed` | internal | `found`, `supported` / `version` |

`xhr_*` (`xhr_access_blocked`, `xhr_service_unavailable`, `xhr_api_protocol_error`, `xhr_players_changed`,
`xhr_next_player`) has the params `stage` (`player_load`, `player_show`, `token_refresh`), `http_status`, `retry_after`
(whole seconds, up to a year), `reason` (our own code) and `api_code`. `api_code` is the server's code only when it is
exactly `turnstile`, `auth_required`, `invalid_token`, `konto_robot`, `vpnp_limit` or `ochrona_godz`; any other code is
`null`, because the server could put anything there. The error `code` and `retryable` do not depend on the unknown one.

The same checks apply to errors inside successful replies: `probe_hosts.stopped` is an error object like the above, and
a job's `last_error` takes its codes from the executor (`transfer.*`, `source.*`, `resume.*`, `recovery.*`, `store.*`,
`executor.*`, `job.interrupted`, `network.lost`) besides this table. A stored code this version does not know is shown
as `unknown` with no params; a batch result's `code` likewise. The stored row does not change.

## DTOs

- **series** `{id, slug, title, url}`; **episode** `{number, title, url}`; **player** (v1) `{online_id, player,
  lang_audio, lang_subs, max_res, date_added, subs_author, source}`.
- **criteria** `{audio, subs, quality}`: `audio` `any` or a language; `subs` `any`, `none` or a language; `quality`
  `best` or `max:<height>`. One-off overrides take any subset.
- **variant identity** `{label, height|null, protocol, container|null}`; **stream variant** adds `url`, `mime`,
  `headers`.
- **playback_session** `{id, series_id, number}`.
- **watch** `{series_id, number, revision, last_opened_at, opened_via, position_ms, duration_ms, position_at, watched,
  watched_source, watched_at}`; a missing row is revision 0 with nothing known.
- **job** `{job_id, revision, queue_pos, series{id,title}, episode{number,title}, state, wait_reason, stop_target,
  criteria, alternatives, selection_mode, source, variant, cellular_allowed, attempts, retry_count, not_before,
  bytes_done, bytes_total, has_partial, last_error{code,params}, interaction{scope,host,online_id}|null,
  offline_item_id, created_at, updated_at, completed_at, actions[]}`; `actions` ⊆ `pause, resume, cancel, retry,
  allow_cellular, choose_source, retry_interaction`.
- **item** `{item_id, revision, series_id, number, status, file_name, size_bytes, audio, subs, height, variant_label,
  protocol, container, source_player, created_at, verified_at}`.
- **preferences** `{audio, subs, quality, download_network, auto_alternatives, max_active_downloads, revision}`.
- **batch result** `{results: [{item_id, result: ok|skipped|failed, code, file_name?}], interrupted?: "cancelled",
  not_attempted?: [item_id]}`.

## Methods

### Runtime and handles

| method | request | response |
|---|---|---|
| `bridge_info` | — | `{contract, methods, capabilities{interaction_grants:false, events_pull, events_push, platform_storage, platform_export, cancel_before_start}, limits}` |
| `create_engine` | `cache_dir, history_path, xhr_backend?, antibot_delay_sec?, access?{flaresolverr_url, use_flaresolverr}, diagnostics_dir?, storage?{kind:fs,root}\|{kind:platform,handle}, network?` | `{engine_id, contract}` |
| `close_engine` | `engine_id` | `{cancelled_operations, closed_sessions, delivery_ended}` |
| `engine_status` | — | `{sessions, running_operations, listener_errors, engine_started, events_dropped}` |
| `set_access` | `access` | `{dropped_sessions}` (this handle only) |
| `runtime_close` | `db_path?` (else the handle's runtime), `timeout_ms?` (10000) | `{ended, executor_ended, delivery_threads_alive, operations_running}`; `ended` only once every operation of the runtime has returned and every push thread, including those of closed handles, has ended |

### Catalogue (v1)

`search {query}`, `metadata {url}`, `metadata_many {urls}`, `episodes {series | url}`, `open_episode {episode}`,
`select {session_id, filter?{lang,subs,player_name}, purpose?}`, `resolve {session_id, online_id, candidate_ids?,
policy?, rank_by_health?, force_fresh?, quality?}`, `probe_hosts {session_id, candidate_ids?}`,
`reload_episode {session_id}`, `close_session {session_id}`, `history_watch`, `history_downloads`,
`history_record_watch {series, episode}`, `history_record_download {series, episode}`, `history_clear`.

`search` answers `{hits[], total, complete, incomplete_reason, pages_fetched}`; `total` is the site's counter (or
null), and `hits` keep the server order. With `complete: false` they are the usable part of the result, not necessarily
its beginning; `incomplete_reason` is one of:

- `invalid_rows` — the parser lost one or more rows; `count_mismatch` — paging ended normally with fewer hits than
  `total`. Gaps can occur anywhere, so a position in `hits` proves nothing: let the user pick, never pick automatically.
- `page_limit`, `http_error`, `access_blocked`, `parse_error`, `empty_page`, `repeated_page` — reading stopped after
  `pages_fetched` readable pages; no gap was detected in `hits`.

`invalid_rows` outranks the others, which are then only logged. Treat an unknown reason as an incomplete result. A first
page that cannot be read is an error, as is a result with rows but not one valid hit.

`episodes` returns the usable rows even when `complete` is false. In particular, `invalid_rows` means the parser
rejected one or more rows and gaps can occur anywhere. Allow manual selection and avoid automatic resume on
incomplete lists. Entries explicitly marked unavailable by the site do not make a list incomplete.

### Preferences and network

| method | request | response |
|---|---|---|
| `preferences_get` | — | preferences |
| `preferences_update` | `changes{audio?, subs?, quality?, download_network?, auto_alternatives?, max_active_downloads?}, expected_revision` | preferences |
| `network_set` | `kind: wifi\|cellular\|offline` | `{kind, sessions_closed}` |
| `network_get` | `playback_session?` | `{kind}`; with a viewing also `cellular_allowed` (that viewing is open and holds the consent; since 2.1) |
| `storage_changed` | — | `{executor_notified}` |

### Watching

| method | request | response |
|---|---|---|
| `playback_begin` | `series, episode` | `{playback_session, watch}` |
| `playback_prepare` | `playback_session, series, episode, criteria?, prefer_local? (true), session_id?, online_id?` | local `{mode:"local", item_id, item, target{kind:file\|content_uri, value}, other_local_copies, resume}` or online `{mode:"online", session_id, source, matches_criteria, criteria, variant, variants, variant_changed, other_local_copies, resume}`; `resume {position_ms, duration_ms, watched, watched_source}` |
| `stream_refresh` | `session_id, playback_session, variant?` | online fields |
| `playback_allow_cellular` | `playback_session` | `{allowed}` |
| `playback_position` | `playback_session, seq ≥ 1, position_ms, duration_ms?` | `{accepted}` |
| `playback_ended` | `playback_session, seq, position_ms, duration_ms` | `{accepted, watch}` |
| `playback_close` | `playback_session` | `{closed}` |
| `watch_set_watched` | `series_id, number, watched, expected_revision` | `{watch}` |
| `watch_get` | `series_id, numbers?` | `{episodes: [watch]}` |
| `watch_series` | `series_id` | `{last_opened, episodes}` |
| `watch_recent` | `limit?` (50, ≤ 500) | `{series: [{series, watch}]}` |
| `watch_open_in_browser` | `series, episode, session_id?, online_id?` | `{target: source\|episode_page, url, watch}` |
| `episode_next` | `series_id, current, episodes?` (numbers in the known order) | `{basis: listing\|none, next{number, local_copy}\|null, later_local_copy{number, item}\|null}` |

Client obligation: after `playback.consent_required`, stop new player transfers, let the buffer play and do not call
`stream_refresh` until `playback_allow_cellular`. After a resync, `network_get` with the viewing tells whether the consent still holds;
the kind alone does not.

### Queue

| method | request | response |
|---|---|---|
| `queue_preview` | `series, episodes, selection{mode: episodes\|range\|unwatched, numbers?, range?}, criteria?, alternatives?, cellular_allowed?` | `{plan{series, episodes, criteria, alternatives, selection, cellular_allowed, basis_seq}, skipped[{number, reason}]}` |
| `queue_enqueue` | `plan` (from the preview; episodes may be removed) | `{added: [job], skipped: [{number, reason: already_queued\|already_downloaded\|changed_since_preview}]}` |
| `queue_snapshot` | `states?` | `{queue_revision, jobs, executor{state, stuck_jobs}}` |
| `queue_job` | `job_id` | `{job}` |
| `queue_pause`, `queue_resume`, `queue_cancel`, `queue_retry`, `queue_retry_interaction` | `job_id, expected_revision` | `{job}` |
| `queue_allow_cellular` | `job_id, allowed, expected_revision` | `{job}` |
| `queue_job_sources` | `job_id` | `{session_id, sources: [player + {matches_criteria, identity}], partial{source, variant}\|null}` |
| `queue_choose_source` | `job_id, session_id, online_id, variant?, restart?, expected_revision` | `{job}` |
| `queue_reorder` | `job_ids` (every open job, new order), `expected_revision` (queue revision) | `{queue_revision}` |

### Library (`library_list` and `library_item` read the database; the others need `storage`)

| method | request | response |
|---|---|---|
| `library_list` | `series_id?, status?` | `{items}` |
| `library_item` | `item_id` | `{item, watch}` |
| `library_verify` | `item_ids?, deep?` | batch |
| `library_delete` | `item_ids` | batch |
| `library_retry_deletes` | — | batch |
| `library_export` | `item_ids, target{kind: directory, path}\|{kind: platform, handle}, on_conflict? (fail\|rename)` | batch; not idempotent |

### Executor

| method | request | response |
|---|---|---|
| `executor_start` | — | `{state, already_running, recovery{counts, ids, orphans}\|null}` |
| `executor_status` | — | `{state: stopped\|running\|closing, stuck_jobs, owner: self\|other\|unknown}`; takes no lock: `other` is another runtime of this process, an owner in another process shows as `unknown` (and `executor_start` answers `executor.busy`) |
| `executor_stop` | `timeout_ms?` (10000) | `{ended, state, stuck_jobs}` |
| `executor_set_access` | `access` | `{applied_to_running_executor}` |

### Events

| method | request | response |
|---|---|---|
| `events_head` | — | `{epoch, seq}` |
| `events_next` | `cursor{epoch, seq}, max? (100), wait_ms? (0)` | `{epoch, events, next_seq, resync}` |
| `events_status` | — | `{epoch, oldest_seq, head_seq, listener_errors, dropped}` |

Event: `{epoch, seq, type, at, op_id|null, data}`. Entity signals (each with a revision): `job.changed {job_id,
revision, state, wait_reason, bytes_done, bytes_total}`, `queue.changed {queue_revision}`, `library.changed {item_id,
revision, status}`, `library.removed {item_id, last_revision}`, `preferences.changed {revision}`. Notices:
`executor.state {state}`, `executor.attempt_stuck {job_id}`, `executor.store_unavailable {operation}`,
`session.closed {session_id, reason}`, `network.changed {kind}`, `playback.consent_required {playback_session}`,
`engine.phase {phase, state}`, `engine.clearance {state}`, `engine.host {host, change}`,
`engine.source_failed {player, episode}` (`player` is for display: credentials and URLs in it are replaced by
`<redacted>`, so match sources by id, not by this name); push only: `events.resync_required {reason}` (`seq` null).

Resynchronising: `events_head`, then the snapshots (`queue_snapshot`, `library_list`, `preferences_get`,
`executor_status`), then `events_next` from the head; ignore a signal whose revision is not newer than the one held;
start over on another `epoch` or `resync: true`.
