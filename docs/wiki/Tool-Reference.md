# Tool reference

Your AI app selects tools for your request. Ask it to list the available
tools. The [tool package](Tool-Packages.md) controls which tools are listed.
Your ServiceNow permissions control what each tool can access.

This page describes the tools and their actions. The JSON examples show inputs
for apps that expose tool calls. You can also ask in plain language. Replace
example names and IDs with values from your instance. The [tool schemas](../../tests/fixtures/native_tool_schemas.json) list every input.

## Find records and fields

### `query`

Find records in a table or calculate totals. Provide a table. For a list, also
provide `fields`; `"*"` selects all fields. Use `encoded_query` to filter,
`limit` and `offset` to page, or `order_by` to sort. Use `aggregate` and
`group_by` for totals. Some large tables require a date filter.

By default a reference field is the object ServiceNow returns, such as
`{"value": "<sys_id>", "link": "<API URL>"}`. Set `reference_format` to
`"value"` to receive only the stored sys_id of each field that the dictionary
confirms as a reference. Empty and masked values stay as returned. A field with
an unconfirmed type stays unchanged and produces a warning. This format cannot
be combined with `display_values`. Set `include_url` to `true` to add
`record_url`, a link to the record form on the configured instance, to each
record. A hidden `sys_id` gives no link, and an existing `record_url` field is
never replaced. Neither option applies to `aggregate`.

A list returns one page by default. To read several pages in one call, set
`pagination` to `{"mode": "auto", "page_size": 100, "max_records": 2000}`.
`page_size` can be at most the configured row limit, and `max_records` can be
at most 10,000. Auto pagination applies only to lists. Do not combine it with
`sys_id`, `aggregate`, a `limit` other than the default, or a negative
`offset`. The server adds `sys_id` as the last sort key, so equal sort values
keep a stable order. A call reads at most 100 pages and 2 MiB of returned data.

Check `pagination.complete` before you treat the rows as everything that
matched. It is `true` only when the call read every offset from 0 to a stable
`total` without a short page, an empty page or a repeated `sys_id`. Pages are
read separately, so `true` does not mean a transactional snapshot: records can
change between pages. When the result is not complete, `truncation.reason`
says why and `truncation.next_offset` and `pagination.next_offset` give the
offset to continue from.

| Reason             | Meaning                                                      |
| ------------------ | ------------------------------------------------------------ |
| `max_records`      | The record limit was reached.                                |
| `max_pages`        | The 100-page limit was reached.                              |
| `size_limit`       | The next whole page would exceed 2 MiB. It was not returned. |
| `coverage_unknown` | The response gave no total, so the end cannot be confirmed.  |
| `incomplete_pages` | A page was short, empty or repeated a record.                |

If the first page alone is too large, the call fails with `PAGE_TOO_LARGE`.
Request fewer fields or a smaller `page_size`. If a later page fails, the call
fails and names only the offset of that page. It returns no partial rows and
does not retry.

Arguments for `query`:

```json
{ "table": "incident", "fields": ["number", "short_description"], "limit": 5 }
```

### `query_by_ids`

Read several known records by `sys_id` in one call. It belongs to the `query`
group. Provide `table`, 1 to 1,000 `sys_ids` and an explicit `fields` list;
`"*"` is not accepted. The server removes repeated ids, keeps the first
occurrence, and checks every id before it sends any request. Ids are read in
batches of 50, or the configured row limit if that is lower.

`reference_format` and `include_url` work as for `query`. Set `since` to a UTC
time in the form `YYYY-MM-DD HH:mm:ss` to add `sys_created_on>=` to every
batch. A table that requires a date filter also requires `since`.

The result has three parts:

- `records`: the records found, in the order you supplied the ids.
- `unresolved_ids`: the ids without a record, in input order. A record that does
  not exist and one you cannot see look the same.
- `batches_read`: the number of requests made.

If any batch fails, the call fails with the batch number and returns no
records. If the records exceed 2 MiB, the call fails with `PAGE_TOO_LARGE`;
request fewer fields or ids. The call does not retry.

Arguments for `query_by_ids`:

```json
{
  "table": "sys_user",
  "sys_ids": ["00000000000000000000000000000000", "11111111111111111111111111111111"],
  "fields": ["user_name", "name"]
}
```

### `workflow`

Inspect classic Workflow Engine workflows and trace one requested item. It
reads the `wf_*` tables. Use `flow` for Flow Designer. Choose an `action`:

- `inspect` reads one workflow. Provide either its exact `name` or its
  `sys_id`. `version` is `published` (the default) or the `sys_id` of one of the
  workflow's versions. The result lists the workflow, all visible versions,
  activities with their variable names, transitions with their conditions, the
  catalog items bound to the workflow, and `script_references`.
- `trace` shows what happened to one requested item. Provide `record`, either
  a RITM number or an `sc_req_item` `sys_id`. The result lists each visible
  workflow context with the version it actually ran, not the version that is
  published now. It also lists the possible transitions of that version and
  the observed history, oldest first.

To debug an item, call `trace` first. Then call `inspect` with the returned
workflow and version ids.

Script text is not returned by default. Set `include_scripts` to `true` to
receive the text of confirmed script variables. Each script is cut at 32 KiB
and a call returns at most 128 KiB of script text; a cut script has
`truncated: true`. Values are masked by their variable name too.
`script_references` lists class names found in `new Name(` calls. They are
candidates, not proof that the code runs.

If `inspect` cannot choose one workflow or version, the call fails with
`AMBIGUOUS_MATCH` and lists the candidates in `outcome`. Repeat the call with a
`sys_id`. If no version is published, it fails with `NO_PUBLISHED_VERSION` and
lists the versions in `outcome`. Pass one of those ids as `version`. The server
never picks the most recently updated version.

History tables vary between instances. If the history columns cannot be
verified, `trace` still returns the contexts, sets `history_available` to
`false` and warns that steps are missing. A missing or hidden row is not proof
that a record does not exist. Use `since` (`YYYY-MM-DD HH:mm:ss`, UTC) where a
table requires a date filter. For `inspect`, `limit` and `offset` apply to each
section. For `trace`, they apply to the history only: every call lists all
contexts up to the server row limit. `truncation` names the offset to continue
from.

Arguments for `workflow`:

```json
{ "action": "trace", "record": "RITM0010001" }
```

### `describe`

Find tables and field details. Supply `table` for its fields. Use `list_tables`
to search table names, or `list_script_fields` to find script fields. Set
`include_docs` to request field help and documentation links.

Arguments for `describe`:

```json
{ "action": "list_tables", "name_filter": "incident" }
```

### `record_read`

Read one record by `sys_id` or an exact value in its `name` field. Provide its
`table`. The optional `fields` list selects returned fields. Use `query` for
several records or to find an incident by number. `reference_format` and
`include_url` work as for `query`; the link is returned as `record_url` beside
`sys_id`.

Arguments for `record_read`:

```json
{
  "table": "incident",
  "sys_id": "00000000000000000000000000000000",
  "fields": ["number", "short_description"]
}
```

### `record_fingerprint`

Compare selected fields without returning their contents. Use the `record_read`
group. Supply a `table`, a `sys_id`, and a nonempty list of unique, direct
field names. Wildcards and dot-walked paths are not supported.

Arguments for `record_fingerprint`:

```json
{
  "table": "sp_widget",
  "sys_id": "00000000000000000000000000000000",
  "fields": ["client_script", "script"]
}
```

To compare two instances, run this call on the source connection. On the target
connection, repeat the call with the same arguments and add an `expected`
object containing only `table`, `sys_id`, and `fields` from the first result's
`data`. The table and record ID must match. Each server reads its own instance.

Each entry in the returned `fields` contains a SHA-256 digest (`sha256`), the
UTF-8 byte count (`length`), and a `type` (`text`, `bool`, or `null`). Text
preserves whitespace and line endings. Reference fields use the stored ID.
Boolean values use `true` or `false`, and null uses `null`.

`changed` lists differences in type or digest. Without `expected`, it is empty.
Check `unverified` on both results: masked, missing, or otherwise unverifiable
fields do not establish equality. Fields outside the selection, such as
`sys_updated_on`, do not affect the comparison.

### `update_set`

Inspect update sets and compare captured fields with the current records on
this connection. This read-only tool does not move, preview, or commit a set.

- `current` reports whether the server can establish the active scope and
  update set for this authenticated request. The available REST APIs do not
  establish that context. The tool returns `verified: false` and `null` for
  `scope`, `update_set`, and `source`. It never changes user preferences.
- `list` returns local sets, most recently updated first. Omit `sys_id`.
- `inspect` takes a local set `sys_id`. It lists children, Customer Updates,
  and duplicate names on the visible page without retrieving XML.
- `verify_capture` takes a local set `sys_id`, `table`, and `record_id`. It
  checks the exact Customer Update name in the requested local set. A unique
  match supplies `customer_update_id` and `actual_update_set`. The separate
  `matches` list shows history across sets. Its `limit` and `offset` do not
  restrict the local check, even when the selected entry is on another page.
- `compare` checks the current page of Customer Updates in a local set.
  A matching record is `unverified` if the page skips or omits results: another
  page could contain the same name. Visible differences still show `mismatch`.
  Use `verify_capture` for a single record to check its name across sets.
- `transport_status` takes an imported set `sys_id` and returns its state,
  timestamps, and linked Customer Updates. Even `committed` does not verify
  the contents.
- `preview_problems` lists visible problems for an imported set `sys_id`.
  It does not start a platform preview. Status values are reported as stored.

Arguments for `update_set`:

```json
{
  "action": "verify_capture",
  "sys_id": "00000000000000000000000000000000",
  "table": "sp_widget",
  "record_id": "11111111111111111111111111111111",
  "fields": ["client_script", "script"]
}
```

For `compare` and `verify_capture`, specify unique direct `fields` or omit
`fields` to use script fields identified by the dictionary. The tool compares
stored values without returning XML or field contents. It accepts up to 2 MiB
of UTF-8 per XML payload and rejects DTDs and entity declarations.
If the XML contains one identifiable primary record and related records, only
the primary record is compared. A warning and `related_records_excluded`
report how many related records were skipped. Multiple primary candidates
cannot establish a match. A structured XML field is `unverified` if selected;
it does not prevent comparison of other fields.

`capture_status` distinguishes matching evidence (`verified`), different
content (`mismatch`), a match only in another set (`different_set`), no visible
match (`not_observed`), multiple candidates (`ambiguous`), and insufficient
evidence (`unverified`). A DELETE requires a matching deletion entry. Neither
an inaccessible record nor a missing record proves deletion. A matching
snapshot does not establish when a change was captured.

`limit` (default 20) and `offset` (default 0) apply to each listed section.
Check `warnings` and `truncation` before drawing conclusions from a page.

`dependencies` takes a local set `sys_id` and returns direct edges from the
page's Customer Updates: dictionary references and `new Name(...)` Script
Include candidates. It is not recursive. `resolution` describes this source
instance, never the target. If `complete` is false, edges can be missing; see
`gaps` and `truncation`. If `set_index.complete` is false, an edge that is not
`in_set` can still point into the set. Script names match only in the source
record's scope or with an explicit `global.` prefix. Static calls without
`new`, `extendsObject`, and `GlideAjax` targets are not resolved.

`verify_deployment` runs on the target after the last commit. Supply
`remote_ids` in commit order and list every record of the release in
`expected`: `{table, sys_id, fields}` from `record_fingerprint` on the source,
or `{table, sys_id, action: "DELETE"}`. The last set that contains a record
supplies its final version. `order_status` uses only `commit_date`: a decrease
is a `mismatch`; equal or missing dates are `unverified`. `verdict` is
`verified` only if every set, problem list, object, and direct dependency was
read completely and agrees. A record in the sets that is not in `expected` is a
`mismatch`. An expected deletion needs a captured DELETE; because a hidden
record looks like a deleted one, it is at best `unverified`. Records with
several primary entries in one payload, such as flows, stay `unverified`. Reads
are separate requests, not a snapshot. Nothing is rolled back.

`job_status` takes the job id returned by `apply_change` after an
`update_set_preview`.

### `record_version`

`history` lists the stored versions of one configuration record on this
instance, newest first. `diff` compares two version ids from `history`;
`version_a` is the older one. Without `field`, `diff` returns only the names of
added, removed, and changed fields. With a script `field`, it adds a unified
diff (cut at 32 KiB) and heuristic lists of added and removed method names.
Masked and structured fields appear in `unverified`.

`sys_recorded_at` is an opaque ordering counter, not a time.
`sys_created_on` is when the version row was stored; `object_updated_on` is the
date inside the stored record. A version does not prove a production commit,
and an empty list does not prove that no version exists: administrators can
suppress versions per table. `since` filters `sys_created_on` and is required
if the date policy covers `sys_update_version`. `limit` (default 10) and
`offset` apply to `history` only.

```json
{
  "action": "history",
  "table": "sys_script_include",
  "sys_id": "00000000000000000000000000000000"
}
```

### `atf`

Read Automated Test Framework definitions and results. The tool does not start
tests. `list_tests` lists definitions. `inspect_test` takes a `sys_atf_test` id
and returns the ordered steps; step input values are not returned. `get_result`
and `get_step_results` take a `sys_atf_test_result` id. To find executions,
query `sys_atf_test_result` with `test=<test>`. ServiceNow deletes results
after 30 days by default. `state` is the stored status; treat only
`outcome: passed` as success. `outcome_reason` explains any other verdict:

| `outcome_reason`          | Meaning                                                              |
| ------------------------- | -------------------------------------------------------------------- |
| `STEP_FAILED`             | A visible step failed.                                               |
| `FAILING_STEP_REFERENCED` | The run points to a failing step.                                    |
| `STEP_NOT_PASSED`         | A step is running, skipped, ignored, or similar.                     |
| `STEPS_INCOMPLETE`        | Steps are hidden, unreadable, uncounted, absent, or more than 1,000. |
| `STATE_NOT_CONCLUSIVE`    | The stored status itself is not mapped.                              |

### `resolve_choice`

Look up a choice field's stored value. Provide `table`, `field`, and its exact
`label`. Leave out `label` to request the available mapping.

Arguments for `resolve_choice`:

```json
{ "table": "incident", "field": "state" }
```

## Read related information

### `attachment`

Use `list` for a record's attachments. Provide `table` and `table_sys_id`.
Use `get` or `download` with an attachment `sys_id`. Use `download_by_name`
with the parent record and exact `file_name`.

Use `extract_text` with an attachment `sys_id` to read the text of a PDF. The server needs the
Poppler program `pdftotext` on its `PATH`; it is not installed automatically. Without `pages`, the
tool reads pages 1 to 10. Give `pages` as unique, ascending page numbers starting at 1; the first and
last page must be within one range of 20 pages. `truncation.next_page` shows where to continue; more
pages might not exist. `pages_without_text` lists blank, image-only, or unreadable pages. The tool
does not perform OCR. The file limit is 10 MiB, the text limit is 1 MiB, and the time limit is 10
seconds. On `PDF_EXTRACTION_FAILED`, read `error.outcome.reason`.

```json
{ "action": "extract_text", "sys_id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "pages": [2] }
```

### `analysis`

Use `ritm_variables` for a requested item's answers. Use `journal_history` for
journal entries such as comments and work notes. Supply the record `sys_id` and,
for journal history, its `table`. `describe` lists available actions.

Use `request_trace` to read a whole catalog request in one call. Give either a
`number` (`REQ`, `RITM` or `SCTASK` followed by digits) or `table` and `sys_id`
for an `sc_request`, `sc_req_item` or `sc_task`. The server follows the
`request_item` and `request` references up to the request and returns every
item and task below it. `root` is the request and `selected` is the record you
asked for. Rows are linked by `sys_id`, and `active` and `state` are the stored
values. Check `observations` first.

`include` selects sections. The default is `items`, `tasks` and `approvals`.
Add `variables`, `journals`, `attachments`, `workflow` or `assets` as needed.
Journal text is returned only when you include `journals`. Attachments return
metadata only. `workflow` lists the contexts of each item; use the `workflow`
tool with `trace` for the step history. `limit` and `offset` apply to each
section, and `truncation` names the offset to continue from. `since`
(`YYYY-MM-DD`) overrides the 90-day journal window. A table that requires a
date filter and that an included section reads also requires `since`.

`observations` lists facts about stored values, each with a `code` and the
affected `ids`:

| Code                           | Meaning                                                                     |
| ------------------------------ | --------------------------------------------------------------------------- |
| `CLOSED_ITEM_OPEN_TASK`        | An item is not active, but one of its tasks is.                             |
| `ACTIVE_REQUEST_NO_OPEN_ITEMS` | The request is active, but no item is.                                      |
| `CLOSED_ITEM_SKIPPED_TASK`     | An item is not active and one of its tasks has the confirmed skipped state. |
| `APPROVED_NO_ACTIVITY`         | An approval is approved and no visible item or task shows later activity.   |
| `UNRESOLVED_RELATION`          | A reference points to a record that is not visible.                         |

An observation appears only when every section it depends on is complete. If a
section is partial or a parent is hidden, the result warns and draws no
negative conclusion. The trace does not decide whether something was delivered
or cancelled. `NOT_FOUND` means no visible record matches, not that none
exists. `AMBIGUOUS_MATCH` lists candidates in `outcome`.

Arguments for `analysis`:

```json
{ "action": "describe" }
```

### `audit`

Use `history` for a record's field changes. Provide `table` and `sys_id`. Use
`check_table`, `check_field`, or `check_fields` to inspect audit settings.
`describe` lists the actions. History defaults to the last 90 days.

Arguments for `audit`:

```json
{ "action": "describe" }
```

### `service_catalog`

Browse catalogs with `catalogs_list`, `catalog_get`, `categories_list`, and
`category_get`. Use `items_list`, `item_get`, or `item_variables` for items and
their questions. Lists accept `limit` and `offset`.

Other read actions are `cart_get`, `delivery_address`, `delegation`,
`wishlist_get`, `wishlist_item_get`, `get_invalid_delegated_users`, and
`variable_display_value`. Inputs depend on the action. For example, an item
lookup needs its `sys_id`.

Arguments for `service_catalog`:

```json
{ "action": "catalogs_list", "limit": 5 }
```

## Inspect the instance

### `flow`

Use `inspect` or `contract` for a flow's saved definition. Identify it by
`sys_id` or `name`. Use `find_by_table` or `list_triggers` to find relevant
triggers. `decode_values` reads an encoded value. `validate` checks saved V2
structure; it does not prove that a flow will run successfully. `validate` and
`status` need the flow `sys_id`. For `status`, add `execution_sys_id` to read
an existing execution. `describe` lists the actions.

This tool cannot change or run flows.

Arguments for `flow`:

```json
{ "action": "describe" }
```

### `investigate`

Use `describe` to discover diagnostics and their inputs. Use `run` with a
`name` and its `params`. Use `explain` to inspect a finding. Treat findings as
leads to check, not a confirmed root cause.

Arguments for `investigate`:

```json
{ "action": "describe" }
```

### `code_search`

Search indexed code with `search` and a `term`. Add `table` to narrow results.
Use `list_tables` to see searchable tables, or `describe` for options. The
search depends on the instance's code index and your access.

### `cmdb`

Use `query` to search a CMDB class and `get` to read one item. Use `meta` for
class details. Provide `class_name` for these actions. `describe` lists the
available actions.

## Prepare and apply changes

Write tools require a selected write group and permission to change the target.
The configured environment must also allow writes. Preview first. Review the
result before applying it; the server does not enforce human approval.

### `record_preview`

Prepare `create`, `update`, or `delete` for a `table`. For an update or delete,
provide the record `sys_id`. For a create or update, provide a `data` object
with the fields and values.

For `string` fields with a known positive `max_length`, the server checks the
character count at preview and again before writing. It never shortens the
input. If a value is too long, `FIELD_LENGTH_EXCEEDED` reports `field`,
`max_length`, and `provided_length` in `error.outcome`. No record is written.
Correct the value and create a new preview, even if the limit changed after
the first preview.

Set `verify_capture` to `true` to check for a new or changed Customer Update
when you apply this preview. This option does not select a scope or update set.
For updates and deletes, the preview records the visible Customer Update
revisions. Before writing, the server checks the XML of up to eight existing
Customer Updates, prioritizing the expected set and then recent revisions.
A create uses the ID returned by the write.

To require a specific context, supply **both** `expected_scope` (`global` or a
scope ID) and `expected_update_set` (a local set ID). These inputs also request
capture verification. The server requires evidence of the effective session
and a matching in-progress set at preview and immediately before the write.
A mismatch stops the change with `CONTEXT_MISMATCH`. Without a documented way
to establish the session, strict binding stops with `CONTEXT_UNVERIFIED`.
A saved preference or the browser's update set picker is not proof.

For an update, `preview_format` defaults to `full` (old and new values). Set it
to `unified_diff` to see changed lines in text fields. Only this format accepts
`context_lines` (0–10, default 3). Other values and masked fields keep the
`old` and `new` format.

Each text diff in `summary.diff` is limited to 32 KiB of UTF-8 and ends on a
complete line. If `truncated` is `true`, review the full change before applying
it. Always submit the complete replacement text in `data`. The preview format
never changes what `apply_change` writes.

Arguments for `record_preview`:

```json
{
  "action": "update",
  "table": "incident",
  "sys_id": "00000000000000000000000000000000",
  "data": { "description": "First line\nRevised line\nLast line\n" },
  "preview_format": "unified_diff",
  "context_lines": 1
}
```

### `attachment_preview`

Prepare `upload` or `delete`. An upload needs the parent `table`,
`table_sys_id`, `file_name`, and `content_base64`. A delete needs the attachment
`sys_id`. The decoded upload limit is 10 MiB.

### `service_catalog_preview`

Prepare catalog requests with `order_now`, `add_to_cart`, `cart_submit`,
`cart_checkout`, or `submit_producer`. Guide actions are `checkout_guide` and
`submit_guide`. Cart and wishlist actions are `add_to_wishlist`,
`cart_item_update`, `cart_item_delete`, and `cart_empty`. Required IDs and
variables depend on the action. Read the item or cart before preparing a change.

### `update_set_preview`

Transport one standalone set between instances. This tool is in the
`update_set_write` group, which no preset includes. The steps are `retrieve`
(with the source set `sys_id` and `source_id`), `preview_import`, and `commit`
(both with the imported set `sys_id`). Each step needs its own preview and
`apply_change`. Wait until `job_status` is terminal, then check the set.
`retrieve` does not return the imported set id; use `imported_set_check` in the
result. The instance property `glide.update_set.auto_preview` can start a
preview after retrieval.

`commit` needs state `previewed`, an unchanged revision, and no unresolved or
unreadable preview problem. It never forces a commit. Sets in a batch are
refused. Export and import of XML files are not supported: no REST API exists
for them. The target needs an approved source (see
[Configuration](Configuration.md#update-set-transport)) and the
`sn_cicd.sys_ci_automation` role. After `UNKNOWN_OUTCOME`, check the platform
state first; never repeat the step without that check.

### `apply_change`

Pass the reviewed `preview_token` to apply a prepared change. A token expires
after 300 seconds and can be used once, including after a failed attempt. If the
result is `UNKNOWN_OUTCOME`, check the target in ServiceNow before preparing
another change. Do not replay the request automatically.

After a successful record change, the server reads the target once. Check
`data.verification.status` separately from the write result:

- `verified`: all submitted fields matched the stored values.
- `mismatch`: a value or record ID differed, or a deleted record was still visible.
- `unverified`: the read failed or a field could not be checked.
- `not_visible`: the read after a delete returned HTTP 404. This does not prove
  the record was physically deleted.

`data.verification.fields` lists only differences and fields the server could
not check. It reports `value_changed`, `possible_truncation` (a shorter,
nonempty prefix), or `not_visible` without returning field values. A mismatch
takes precedence over an unreadable field. Check the record before deciding
whether another change is needed. The server never retries the write.

If you requested capture verification, check `data.verification.capture`
separately. `capture_status` describes the observed Customer Update, not the
success of the write. The comparison uses the stored values from the same
readback. For an existing Customer Update, a change to the timestamp or
revision counter alone is not enough. Identical XML gives `not_observed`.
If the earlier XML could not be checked, a reused ID gives `unverified`.
`not_observed` can mean registration is delayed. Use the returned `table` and
`record_id` with `update_set` and `action: "verify_capture"` on the intended
local set. That lookup checks the current snapshot, not when it was captured.
Do not replay the write or move Customer Updates automatically.

## List packages

### `list_tool_packages`

List preset names and their tool groups. This tool is available even when no
other groups are selected. See [Tool packages](Tool-Packages.md) to choose a configuration.
