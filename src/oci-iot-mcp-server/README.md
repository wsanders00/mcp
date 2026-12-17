# OCI IoT Platform MCP Server

## Overview

This server provides MCP tools for interacting with the Oracle Cloud Infrastructure (OCI) IoT Platform
service. It includes:

- OCI IoT management tools backed by the Python SDK
- OCI IoT Data API tools backed by the OCI Internet of Things Platform Data API
- Operator-friendly wrappers for friendly identifier lookup, ORDS token minting, and polling workflows

## Running the server

```sh
uv run oracle.oci-iot-mcp-server
```

An ordinary launch explicitly selects stdio, including when the environment sets
`FASTMCP_TRANSPORT`. HTTP requires one of the four documented mode flags. Unknown
or conflicting flags stop startup.

### Read-only stdio modes

Choose a mode when starting the process. Substitute the target IoT domain OCID for
`$IOT_DOMAIN_ID` and use the [configured OCI authentication](#configuration).
Without a mode flag the server retains its full 73-tool catalog, including operations
that change resources or issue credentials.

| Launch command | Available tools |
| --- | --- |
| `uv run oracle.oci-iot-mcp-server --explore-domain "$IOT_DOMAIN_ID"` | `get_model_context`, `trace_twin_relationships` |
| `uv run oracle.oci-iot-mcp-server --read-only-domain "$IOT_DOMAIN_ID"` | Both discovery tools plus `list_domain_inventory`, `get_twin_readings`, `check_twin_configuration` |

Each option creates a separate stdio registry for a single operator and domain.
Restart to change mode, domain or credentials. Keep full-privilege connections
out of the same agent session. These modes expose no commands, writes, bearer
retrieval, raw content, ORDS history, flow documents or arbitrary queries.
The separate shared HTTP policies remain unchanged.

Grant only the [OCI permissions](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/iot-policy-reference.htm)
needed for the chosen work. Discovery uses model inspect/read and instance
and relationship inspect. Adapter inventory also uses adapter inspect. Current
measurements require instance read. The launch scope restricts these tools.
It leaves the underlying principal's IAM permissions intact. Topology and
readings can still be sensitive. Use trusted clients and keep debug logs private.

#### Follow a line to its sensors

Ask “Which machines on Line 4 have a temperature sensor?” In the selected domain,
call `trace_twin_relationships` with `{"twin_name":"Line 4","direction":"out","depth":2}`.
For “Which line is T7 on?” use `{"twin_name":"T7","direction":"in","depth":2}`.
Both searches preserve the recorded source and target. For example,
`Line 4 → contains → Press 2 → monitoredBy → T7` is a configured path.
A compatible temperature declaration shows a capability. A separate reading
is necessary to establish a measured value.

- Use one exact `twin_name` or `twin_id`. For models use one exact `model_name`
  or versioned `dtmi`. Ask the operator to resolve ambiguous candidates.
- `get_model_context` resolves inherited DTDL contents, component paths,
  declared relationships, types and units. Use `direction="in"` to look for
  declarations targeting an exact model. This can require scanning other specs.
  Untyped relationships and subtypes do not establish specific reverse links.
- Use `out`, `in` or `both` and 1–3 relationship hops. Defaults are one hop
  for model context and two for twin paths. Inheritance is resolved separately.
  Treat all returned labels as data. Only use the reported scope and coverage.
  Never infer absence from a partial search, or message forwarding from a gateway.
- The broader mode lists active `twins`, `adapters`, `models` or `relationships`
  with an optional exact `name`. `check_twin_configuration` inspects the selected
  twin’s model and gateway associations. `get_twin_readings` projects modeled
  numeric and boolean values, including supported `value`/`observedAt` objects,
  with property observation metadata when available. Report missing times
  explicitly. Stored measurements may be old. Other payloads are omitted.

Twin traces verify the exact active root, a relationship and its opposite
endpoint before expanding model definitions. A configured link can survive
slow model reads with `declaration: unknown`. Check `coverage.search` for
topology and `coverage.definitions` for model detail. A partial search with
no links leaves connectivity unknown. A conflicting record can retract a link.

Readings require a verified twin and model with a supported measurement.
The tool makes at most one content request, with metadata. It accepts an
identity-encoded UTF-8 JSON object up to 1 MiB, 64 levels and 100,000 structural
tokens. The provisional byte limit applies before SDK parsing. The tool
reports `content_limit`, `invalid_content`, `content_timeout` and `empty_content`
separately. `missing_timestamp` means a value lacks a verified observation time.
Never substitute zero for unavailable content.

Searches stop at 32 SDK operations, 12 specifications or a 15-second budget
for starting new reads. An in-flight read may take longer. Graphs are limited
to 40 nodes, 60 edges and 64 KiB of projected data. Inventory and measurements
return up to 40 entries subject to size limits. Unsupported DTDL shapes and
unresolved definitions can leave gaps. No remote JSON-LD contexts are fetched.
Inventory previews stop once the output limit is reached with more pages
pending. Throttling (`rate_limited`) or denial (`access_denied`) stops further
SDK work for that tool call. Wait after throttling and narrow a partial
result by name, direction or depth. Queries span multiple
reads and do not provide a transactional snapshot. Denial or a changed
credential binding suppresses all evidence from the call.

Restricted reads use 3-second connect and 5-second idle read timeouts without
automatic retries. Content reads also check elapsed time against 15 seconds
between blocking operations. This cannot interrupt an in-flight socket read.
The worker retains its single-call lock until it exits, including after client
cancellation. Debug logs separate SDK operations and send attempts, record
monotonic phase offsets and report the first retained link's verification
time separately from total worker time. Offsets overlap. The response arrives
only when the tool returns. Measure any harness waits separately.

An optional client preference is “Group by line, lead with exceptions, preserve
the original units and show the path on request.” A local glossary can map
“monitored by” to a verified model's `monitoredBy` path. Preferences affect
presentation only. This server does not learn from or store conversations.

### Shared cloud-disabled HTTP catalog

The shared HTTP mode serves this server's actual MCP tool catalog over
Streamable HTTP while rejecting every tool call before tool code runs. It is
intended for authenticated local catalog discovery and health checks; it cannot
perform OCI or IoT Data API operations. Default stdio mode is unchanged.

Provide an owner-readable regular caller configuration file with mode `0600`,
owned by the server UID. It contains a JSON object mapping high-entropy bearer
tokens (at least 32 ASCII characters) to non-empty caller identifiers. Keep the
file outside the image and mount it read-only. The tokens authenticate local
HTTP callers; they are not OCI credentials.

```sh
uv run oracle.oci-iot-mcp-server --shared-http-cloud-disabled \
  --caller-config /run/service/callers.json \
  --listen-host 0.0.0.0 --listen-port 8765
```

This mode uses stateless Streamable HTTP at `/mcp`, so it does not consume the
offline fixture's lifetime session slots. Requests and `/healthz` require a
configured bearer token and a local Host/Origin. `/healthz` reports only that
cloud access is disabled and the 73-tool catalog size. Bind/publish the service
only through an isolated internal container network and a trusted loopback
forward; this mode does not enable real OCI access.

### Shared read-only IoT HTTP mode

`--shared-http-read-only` adds an explicitly bounded security-token-backed
mode. It exposes the existing 73-tool catalog but permits only
`get_iot_domain` for the exact policy domain and `get_digital_twin_model` for
an explicit model ID allowlist. Every other tool, target, malformed argument
set, and unauthorized caller is rejected before OCI client construction.
The SDK client is created on the first permitted call and held for one
credential generation; restart the service after reauthentication. Only exact
HTTPS GET endpoints for the configured targets are allowed, with redirects and
environment proxies disabled. The reader serializes OCI operations off the HTTP
event loop. Changed credential files require a restart. If the SDK tries to reset
its session, the request stops before any unguarded retry. Restricted results
use SDK field names such as `display_name`. Standard readers map this to `name` and
can also return the response ETag.

The private JSON policy is version 1 and must be a regular, nonsymlink file
owned by the service UID with mode `0600`. Its fields are `region`, `profile`,
`config_file`, `auth_tenancy_id`, `credential_generation`, `iot_domain_id`,
`iot_domain_group_id`, `compartment_id`, nonempty `model_ids`, and nonempty
`allowed_callers`. The fixed grant requires exactly one model ID and two
distinct caller IDs. The caller-token file must contain exactly two entries,
with those same caller IDs. The referenced OCI config, security token, and private key
must also be regular files owned by that UID with mode `0600`. All three paths
must be absolute; relative and tilde-style paths are rejected before
credential or client construction. The profile must provide a security-token
credential. Do not place real identifiers or
credential paths in checked-in policy examples.

```sh
uv run oracle.oci-iot-mcp-server --shared-http-read-only \
  --caller-config /run/oci/callers.json --read-policy /run/oci/policy.json \
  --listen-host 0.0.0.0 --listen-port 8765
```

The authenticated `/healthz` response reports `cloud_access: read_only`, the
73-tool catalog size, and the two enabled tool names. This mode grants the
same configured read-only sandbox permission to each listed caller.

## Development

From the repository root (`mcp/`), install Moon from the immutable `.protolock`
and set up the pinned toolchains:

```sh
proto install moon --immutable-lockfile
moon setup
uv sync --project src/oci-iot-mcp-server --locked --all-extras --dev
```

The immutable lock selects the platform-specific Moon version. Make the pinned
Python version available before syncing. Local development and built
distributions both use published `oracle-mcp-common` >=0.3.0,<0.4.0 (locked to
0.3.0), compatible with the server's FastMCP 4.2.2 pin. This fork-specific IoT
dependency range overrides the repository's older Common 0.1.x requirement.

Run the focused unit tests with branch coverage; the package enforces a 90%
coverage minimum:

```sh
moon run oci-iot-mcp-server:test
```

Check the lockfile and packaging with:

```sh
moon run oci-iot-mcp-server:lock-check oci-iot-mcp-server:install-check
```

The install check runs the tests and builds and installs the distribution. Run
repository lint after Python source changes:

```sh
moon run root:lint
```

Unit tests use mocked clients and credentials; they do not require OCI
credentials or a live OCI service.

## Tools

| Tool Name | Description |
| --- | --- |
| get_digital_twin_adapter | Retrieves a specific digital twin adapter by its identifier |
| get_digital_twin_adapter_full | Returns the full mapped digital twin adapter payload for debugging and migration workflows |
| get_digital_twin_instance | Retrieves a specific digital twin instance by its identifier |
| get_digital_twin_instance_full | Returns the full digital twin instance SDK payload for debugging and migration workflows |
| get_digital_twin_instance_content | Retrieves the content of a specific digital twin instance by its identifier |
| get_digital_twin_model | Retrieves a specific digital twin model by its identifier |
| get_digital_twin_model_spec | Retrieves the specification of a specific digital twin model by its identifier |
| create_digital_twin_model | Creates a new digital twin model in a specified IoT domain |
| create_digital_twin_adapter | Creates a new digital twin adapter in a specified IoT domain |
| create_digital_twin_instance | Creates a new digital twin instance in a specified IoT domain |
| create_digital_twin_relationship | Creates a new digital twin relationship in a specified IoT domain |
| get_digital_twin_relationship | Retrieves a specific digital twin relationship by its identifier |
| delete_digital_twin_adapter | Deletes a specific digital twin adapter by its identifier |
| delete_digital_twin_instance | Deletes a specific digital twin instance by its identifier |
| delete_digital_twin_model | Deletes a specific digital twin model by its identifier |
| delete_digital_twin_relationship | Deletes a specific digital twin relationship by its identifier |
| update_digital_twin_adapter | Updates a specific digital twin adapter by its identifier |
| update_digital_twin_instance | Updates a specific digital twin instance by its identifier |
| update_digital_twin_model | Updates a specific digital twin model by its identifier |
| update_digital_twin_relationship | Updates a specific digital twin relationship by its identifier |
| derive_domain_context | Derives normalized IoT domain context for ORDS and operator workflows |
| get_data_api_token | Mints and returns an IoT Data API bearer token plus the resolved domain context |
| get_raw_command_by_request_id | Fetches a raw command by its ORDS record ID |
| create_iot_domain | Creates a new IoT domain in a specified IoT domain group |
| create_iot_domain_group | Creates a new IoT domain group in a specified compartment |
| change_iot_domain_compartment | Moves a specific IoT domain to a different compartment |
| change_iot_domain_data_retention_period | Changes the data retention period configuration for a specific IoT domain |
| change_iot_domain_group_compartment | Moves a specific IoT domain group to a different compartment |
| configure_iot_domain_data_access | Configures data access for a specific IoT domain |
| configure_iot_domain_group_data_access | Configures data access for a specific IoT domain group |
| update_iot_domain | Updates a specific IoT domain by its identifier |
| update_iot_domain_group | Updates a specific IoT domain group by its identifier |
| delete_iot_domain | Deletes a specific IoT domain by its identifier |
| delete_iot_domain_group | Deletes a specific IoT domain group by its identifier |
| invoke_raw_command | Invokes a raw command on a specific digital twin instance |
| invoke_raw_command_and_wait | Submits once and reports unconfirmed ORDS candidates with the OCI request ID |
| get_iot_domain | Retrieves a specific IoT domain by its identifier |
| get_iot_domain_group | Retrieves a specific IoT domain group by its identifier |
| list_iot_flow_runtimes_page | Lists one bounded SDK page of Flow Runtimes with pagination and request metadata |
| get_iot_flow_runtime | Retrieves full SDK Flow Runtime metadata and its response ETag |
| get_iot_flow_runtime_flows | Retrieves the complete SDK-decoded flow document and its own response ETag; may contain sensitive configuration |
| get_work_request | Retrieves a specific work request by its identifier |
| list_digital_twin_adapters | Lists digital twin adapters in a specified IoT domain |
| list_digital_twin_adapters_page | Lists one SDK page of digital twin adapters and returns pagination metadata |
| list_digital_twin_models | Lists digital twin models in a specified IoT domain |
| list_digital_twin_models_page | Lists one SDK page of digital twin models and returns pagination metadata |
| list_digital_twin_instances | Lists digital twin instances in a specified IoT domain |
| list_digital_twin_instances_page | Lists one SDK page of digital twin instances with continuation and request metadata |
| list_digital_twin_relationships | Lists digital twin relationships in a specified IoT domain |
| list_digital_twin_relationships_page | Lists one SDK page of digital twin relationships and returns pagination metadata |
| list_all_digital_twin_relationships | Lists digital twin relationships across pages up to a bounded max item count |
| list_iot_domain_groups | Lists IoT domain groups in a specified compartment |
| list_iot_domains | Lists IoT domains in a specified compartment |
| list_work_request_errors | Lists errors for a specific work request |
| list_work_request_logs | Lists logs for a specific work request |
| list_work_requests | Lists work requests in a specified compartment |
| list_compartments | Lists all OCI compartments that the current user has access to |
| list_raw_data | Lists raw data records from the Oracle IoT Data API for a specific IoT domain |
| get_raw_data | Gets a raw data record by identifier from the Oracle IoT Data API for a specific IoT domain |
| list_rejected_data | Lists rejected data records from the Oracle IoT Data API for a specific IoT domain |
| get_rejected_data | Gets a rejected data record by identifier from the Oracle IoT Data API for a specific IoT domain |
| list_snapshot_data | Lists snapshot data records from the Oracle IoT Data API for a specific IoT domain |
| list_historized_data | Lists historized data records from the Oracle IoT Data API for a specific IoT domain |
| get_historized_data | Gets a historized data record by identifier from the Oracle IoT Data API for a specific IoT domain |
| list_raw_command_data | Lists raw command data records from the Oracle IoT Data API for a specific IoT domain |
| get_raw_command_data | Gets a raw command data record by identifier from the Oracle IoT Data API for a specific IoT domain |
| get_twin_platform_context | Returns the control-plane and domain-context resources that explain how a twin is wired into OCI IoT |
| get_latest_twin_state | Summarizes up to 20 records per collection for one twin |
| validate_twin_readiness | Checks snapshot availability, latest observation time and token source |
| list_recent_raw_commands_for_twin | Lists recent raw command records for a digital twin instance |
| list_recent_rejected_data_for_twin | Lists recent rejected ingest records for a digital twin instance |
| wait_for_twin_update | Waits for a twin snapshot update after a given timestamp |
| health_check | Health check endpoint for the OCI IoT MCP server |

## Flow Runtime inspection

Use explicit compartment, domain, and runtime OCIDs with the existing OCI
authentication configuration. `list_iot_flow_runtimes_page` accepts SDK filters
including `iot_domain_id`, `id`, display name, lifecycle state, and sorting. Its
`limit` defaults to 100 and is constrained to 1–100 by this tool. Each invocation
fetches one SDK page; use `opc_next_page` as the next call's `page`, even when
`items` is empty. The caller controls further pagination.

These three tools return `{"ok": true, "data": {...}}` on success or
`{"ok": false, "error": {...}}` on failure. List data includes `items`,
`opc_next_page`, `opc_request_id`, requested `page` and `limit`, `has_more`, and
HTTP `status`. Detail data contains `runtime`; flows data contains `flows`.
Both GET tools include their own `etag`, `opc_request_id`, and HTTP `status`.
A missing ETag is `null`. The flows ETag comes from the flows GET, independently
of the runtime metadata ETag or any Node-RED revision value.

`get_iot_flow_runtime_flows` returns the entire SDK-decoded document, retaining
tabs, configuration nodes, unknown fields, and embedded strings. It preserves
decoded content, rather than original response bytes, and returns an error if
complete JSON serialization cannot be delivered. Protect this result: flow JSON
can contain sensitive configuration and endpoints. The server does not log or
persist the document. See Oracle's
[flow retrieval documentation](https://docs.oracle.com/en-us/iaas/Content/internet-of-things/get-iot-flow-runtime-flows.htm).

Graph interpretation belongs to the calling skill. Runtime metadata and flow
node types do not establish the installed palette, module versions, node help,
or field/output/authentication contracts; inspect the managed editor for that
evidence. A retrieved document may omit secrets and does not prove that
credential-backed nodes can be restored. See Oracle's
[managed editor and backup guidance](https://docs.oracle.com/en-us/iaas/Content/internet-of-things/node-red.htm).

The caller needs `inspect` access to `iot-flow-runtime` for listing, and `read`
access for runtime and flow GETs. These cover `IOT_FLOW_RUNTIME_INSPECT`,
`IOT_FLOW_RUNTIME_READ`, and `IOT_FLOW_RUNTIME_FLOWS_READ`, respectively; see
[IoT IAM permissions](https://docs.oracle.com/en-us/iaas/Content/Identity/policyreference/iot-policy-reference.htm).
An OCI `NotAuthorizedOrNotFound` error retains that ambiguity. The tools do not
broaden discovery or change IAM after a denied read.

## Configuration

The server supports multiple OCI SDK authentication modes through `OCI_MCP_AUTH_TYPE`.
The older `OCI_IOT_AUTH_TYPE` remains supported as a deprecated alias; the canonical
variable takes precedence when both are set.

Supported values:

- `auto`
- `security_token`
- `api_key`
- `instance_principal`
- `resource_principal`
- `instance_principal_delegation`
- `resource_principal_delegation`
- `oke_workload_identity`

If neither variable is set, the server defaults to `auto`.

`auto` uses the selected OCI configuration profile and behaves as follows:

1. If the selected profile directly declares `security_token_file`, the server selects session-token auth. A value inherited only from `[DEFAULT]` does not select session-token auth; `auto` uses API-key auth instead.
2. If no token file is declared directly, `auto` uses standard API-key auth from the selected profile.

When `security_token` is selected explicitly, the selected profile must directly declare
`security_token_file`; a value inherited from `[DEFAULT]` is rejected. A declared session
token that is missing, empty, or otherwise invalid fails closed instead of falling back to
API-key auth. Token-file contents are trimmed before signer construction.

`OCI_CONFIG_FILE` selects the OCI configuration file and `OCI_CONFIG_PROFILE` selects
the profile. If the profile is not set, it defaults to `DEFAULT`.
`OCI_REGION` overrides the configured profile or principal region.
The older `ORACLE_MCP_AUTH_PROFILE` profile selector remains supported temporarily.

`instance_principal` is intended for code running on OCI compute instances with instance principal access.

`resource_principal` is intended for OCI runtime environments that expose resource principal credentials.

`instance_principal_delegation` and `resource_principal_delegation` accept
`OCI_MCP_DELEGATION_TOKEN_FILE`. Inline `OCI_MCP_DELEGATION_TOKEN` and the legacy
`OCI_IOT_DELEGATION_TOKEN` remain supported temporarily with a deprecation warning.
Do not set both the canonical token file and an inline token; the combination is rejected.

`oke_workload_identity` is intended for OKE workload identity environments. You can optionally override the
service account token source with either:

- `OCI_MCP_OKE_SERVICE_ACCOUNT_TOKEN_PATH`
- `OCI_MCP_OKE_SERVICE_ACCOUNT_TOKEN` (deprecated inline form)

The legacy `OCI_IOT_OKE_SERVICE_ACCOUNT_TOKEN_PATH` and
`OCI_IOT_OKE_SERVICE_ACCOUNT_TOKEN` variables remain supported temporarily. Set only
one token source; configuring both a path and an inline token is rejected. Earlier
versions gave the inline OKE token precedence when both were set.

Identity-scoped paths that need an explicit tenancy OCID, such as `list_compartments`, may also require:

- `OCI_MCP_TENANCY_ID_OVERRIDE`

The legacy `OCI_IOT_TENANCY_ID_OVERRIDE` remains supported temporarily.

`auto` still only covers profile-backed security-token and API-key flows. It does not auto-detect
delegation-token or OKE workload-identity auth.

For the direct OCI IoT Data API tools, you can also provide a bearer token through the
`OCI_IOT_DATA_API_ACCESS_TOKEN` environment variable.

For automatic ORDS access, [approve the issuer](#ords-credentials-and-token-behavior)
and provide the following secrets through the existing launch environment.

- `OCI_IOT_ORDS_CLIENT_ID`
- `OCI_IOT_ORDS_CLIENT_SECRET`
- `OCI_IOT_ORDS_USERNAME`
- `OCI_IOT_ORDS_PASSWORD`

## Usage Notes

- For reads, a twin OCID takes precedence over its name and domain qualifiers. A
  domain OCID takes precedence over friendly domain selectors. With both a name and
  short ID, matching either can produce a candidate. Command writes require every
  supplied qualifier to agree. Use unique OCIDs when a name is ambiguous.
- A short-ID search can require up to 100 distinct domain detail reads. An
  inaccessible or missing detail or a reached bound returns `incomplete_lookup`.
- Set `include_page_info=true` on `list_iot_domains`, `list_iot_domain_groups`,
  `list_work_requests`, `list_work_request_errors` or `list_work_request_logs` to get
  `result.items` and `result.opc_next_page`. Pass the token as `page` even after an
  empty page. Omitting the flag preserves the rows-only result. Check `incomplete`
  and `warnings` on compartment scans.
- Domain and group creates retain the HTTP status, request ID and work request ID
  when available. Acceptance can precede completion. Inspect `get_work_request`
  for status, resources, progress and timing. Use the current detail reader's
  `etag` for `if_match` and read the resource back after the change completes.
- DIRECT requires a list of identity group names, ORDS a valid IAM host and APEX
  an initial workspace password. VCN and group lists also accept JSON array strings.
  Configuring an ORDS host in OCI grants no permission to send credentials to it.

- `get_digital_twin_instance_content` supports `should_include_metadata=true` to include digital twin
  instance metadata in the response payload.
- Digital twin instance tools expose gateway-aware OCI IoT fields. `connectivity_type` may be `DIRECT`,
  `INDIRECT`, `GATEWAY`, or `NONE`; indirect twins can include `gateways` with gateway digital twin
  instance OCIDs.
- `list_digital_twin_instances` supports SDK filters such as `connectivity_type`, model identifiers,
  display name, lifecycle state, sort fields, page token, `id`, and `opc_request_id` while preserving
  the existing list return shape.
- Use `list_digital_twin_instances_page` when a caller needs the same instance filters plus one page's
  `opc_next_page`, request ID, page token, limit, and `has_more`. Pass `opc_next_page` as `page` on
  the next call; each call makes one SDK list request.
- `list_digital_twin_relationships` supports SDK filters such as display name, content path, source/target
  twin OCIDs, lifecycle state, sort fields, page token, `id`, and `opc_request_id` while preserving the
  existing list return shape.
- Use `list_digital_twin_relationships_page` when an agent needs `opc_next_page` and request metadata for
  a single SDK page. Use `list_all_digital_twin_relationships` for bounded verifier workflows that need
  to count relationships across pages without dumping an unbounded domain.
- Use `get_digital_twin_instance_full` when inspecting newly released SDK fields before the typed MCP
  response model is updated.
- The instance list returns rows under `result`. Its page-aware counterpart returns rows under
  `result.items` alongside continuation and request metadata.
- Custom operator tools return stable `{ "ok": true, "data": ... }` or `{ "ok": false, "error": ... }`
  envelopes.
- `get_digital_twin_instance_content` returns the SDK content payload. Read its modeled fields when
  it returns an object. String results are delivered as text.

### Find a gateway and report its latest reading

1. Call `list_digital_twin_adapters_page(iot_domain_id=…, display_name=…)`. Compare each
   row's `name` exactly and collect distinct adapter IDs across pages. After the last page,
   zero IDs ends the lookup and multiple IDs require an operator choice.
2. Call `list_digital_twin_instances_page(iot_domain_id=…, connectivity_type="GATEWAY")`.
   In `result.items`, compare `digital_twin_adapter_id` with the selected adapter ID.
   Pass `result.opc_next_page` as `page` on the next call, keeping the same filters.
   For example, page one might contain one similarly named gateway on another adapter.
   Stopping there means **incomplete, one row inspected, zero matches so far**. If page two
   contains one match and ends the scan, report its name and instance ID, backed by two
   pages and two rows inspected. Count distinct IDs. After exhaustion, zero means none
   found in scope and multiple matches require a choice.
3. Call `get_digital_twin_instance_content(digital_twin_instance_id=…, should_include_metadata=true)`
   with the matched instance ID. For a modeled sample containing `temperatureC=23.5` and
   `observedAt=2026-04-22T12:00:00Z`, cite both fields. Compare the associated observation
   times when several readings are present. For a property with service metadata, use its
   `_metadata.<property>.timeObserved` alongside the property value. A value without a timestamp has unknown observation
   time. Metadata alone leaves both the latest value and observation time unknown. A twin's
   last-heard time and the query time cannot date a measurement. If the content read fails,
   report the failure and retain the gateway association. Even with a reading, the
   association establishes configured topology only. Whether this gateway forwarded
   this particular reading remains unknown without an event linking them.

For either scan, continue past a nonempty service page with zero matching rows and a next token.
On a read failure, repeated token, empty service page with a next token, or caller limit with
pages outstanding, report **incomplete**, the counts and matches so far, and the reason.

## IoT Resource Lifecycle Guidance

### Domain group types

See Oracle's [domain group guidance](https://docs.oracle.com/en-us/iaas/Content/internet-of-things/create-domain-group.htm).

New IoT domain groups use `PRODUCTION` or `DEVELOPMENT`. If `type` is omitted,
OCI selects `DEVELOPMENT`, which uses fewer resources for development and
testing. `PRODUCTION` supports scaling and high availability with automatic
failover. A group's type is immutable; create a new group to use a different
type. Existing `STANDARD` and `LIGHTWEIGHT` groups remain available until
2027-04-14. The create and list tools pass supplied type values to OCI without
normalizing them.

### Deleting an IoT domain

See the [OCI IoT release note](https://docs.oracle.com/en-us/iaas/releasenotes/internet-of-things/update-06092026.htm).

OCI rejects deletion of an IoT domain while active digital twin resources
remain. Delete the associated digital twin instances before calling
`delete_iot_domain`. The service enforces this restriction.

### Upgrading a digital twin model

See Oracle's [compatible model version upgrade scenario](https://docs.oracle.com/en-us/iaas/Content/internet-of-things/create-new-model-version.htm).

For an additive model change, create the exact next minor version (`+.1`) in the
same model family and major version, keeping existing model elements and their
contracts unchanged. Then create a new adapter for that model version and
update the existing digital twin instance to use the new adapter. This keeps
the twin's identity. OCI checks model and adapter compatibility; this server
does not validate DTDL compatibility locally or migrate twins automatically.

Major-version changes and changes that break existing model elements are not
compatible with this upgrade path; use a new model and digital twin instance
for those changes. Model downgrades are unsupported. Keep prior models and
adapters available for twins that still use them and for recovery planning, but
do not assume an upgraded twin can switch to an adapter for an older model.

## Agent Workflow Guidance

- `get_twin_platform_context` is the best first call when an agent needs to understand how a twin maps to
  its domain, domain group, adapter, model, gateway topology, and ORDS/Data API context.
- `get_latest_twin_state` examines up to 20 returned rows per collection. For snapshot and historized
  data it selects the newest `time_observed` among those rows and reports the selected record's original
  timestamp. Equally timed rows retain service order. If no row has a usable observation time, it
  returns the first available row with a null timestamp. An empty collection returns a null row and time.
  The raw-command and rejected-data entries use creation time and receipt time, respectively.
  For current property readings, call `get_digital_twin_instance_content` with `should_include_metadata=true`.
  Check `sampled_counts`, `incomplete_sources` and `source_errors` before drawing
  conclusions from an empty source. Healthy sources remain available if another fails.
- `validate_twin_readiness` reports token reuse in `token_access.cache_hit` within
  the check details. The snapshot check reports availability and the latest usable
  observation time. Current reporting stays unknown until a change is observed.
  A cached token does not establish fresh authentication.

## Gateway-Aware Twin Instances

Create a gateway twin:

```json
{
  "tool": "create_digital_twin_instance",
  "arguments": {
    "iot_domain_id": "ocid1.iotdomain.oc1..example",
    "display_name": "factory-gateway-01",
    "connectivity_type": "GATEWAY"
  }
}
```

Create an indirect twin through a gateway:

```json
{
  "tool": "create_digital_twin_instance",
  "arguments": {
    "iot_domain_id": "ocid1.iotdomain.oc1..example",
    "display_name": "pump-17",
    "connectivity_type": "INDIRECT",
    "gateways": [
      "ocid1.iotdigitaltwininstance.oc1..gatewayexample"
    ]
  }
}
```

Update an indirect twin's gateway references:

```json
{
  "tool": "update_digital_twin_instance",
  "arguments": {
    "digital_twin_instance_id": "ocid1.iotdigitaltwininstance.oc1..example",
    "gateways": [
      "ocid1.iotdigitaltwininstance.oc1..gatewayexample"
    ]
  }
}
```

List indirect twins:

```json
{
  "tool": "list_digital_twin_instances",
  "arguments": {
    "iot_domain_id": "ocid1.iotdomain.oc1..example",
    "connectivity_type": "INDIRECT",
    "limit": 100
  }
}
```

List one page of relationships with pagination metadata:

```json
{
  "tool": "list_digital_twin_relationships_page",
  "arguments": {
    "iot_domain_id": "ocid1.iotdomain.oc1..example",
    "limit": 100,
    "lifecycle_state": "ACTIVE"
  }
}
```

Count relationship topology across bounded pages:

```json
{
  "tool": "list_all_digital_twin_relationships",
  "arguments": {
    "iot_domain_id": "ocid1.iotdomain.oc1..example",
    "max_items": 500,
    "page_size": 100,
    "lifecycle_state": "ACTIVE"
  }
}
```

## Friendly Identifier Rules

- `digital_twin_instance_id` and `iot_domain_id` work directly.
- Domain display-name lookup and `domain_short_id` lookup require `compartment_id` so the server
  can scope the control-plane search before returning a short identifier.
- Twin display-name lookup requires the IoT domain selector to resolve first; the twin lookup never
  runs without an identified domain context.
- Friendly lookup requests 100 rows per page and scans at most 100 pages or 10,000 returned
  rows (including duplicate IDs and empty pages toward the page limit). Additional pages add
  control-plane calls and latency. A unique match or absence is reported only after normal
  pagination exhaustion within those budgets, including exactly 10,000 rows on a final page.
- Two distinct matching IDs prove ambiguity; `ambiguous_identifier` returns the first two
  candidates in encounter order and may stop before exhausting the scope. Duplicate IDs are
  counted toward the scan budget but do not create ambiguity.
- Remaining continuation at a budget limit, an oversized response, or a repeated continuation
  token returns `incomplete_lookup` with sanitized page/row counts and OCID retry guidance.
  Retry with an explicit OCID when friendly lookup cannot establish uniqueness or absence.
- Short IDs are derived from the control-plane resources instead of being memorized; helpers such as
  `get_data_api_token` and `derive_domain_context` can surface those identifiers once the related
  domain context is resolved.

## ORDS Credentials And Token Behavior

Start with `derive_domain_context` using an IoT domain name and compartment. Check
`ords_readiness` for the next step. This operation and `get_twin_platform_context`
use OCI access without minting a bearer or scanning IAM. For a current reading,
try `get_digital_twin_instance_content` with `should_include_metadata=true`.

### Approve one issuer per launch configuration

Automatic ORDS access now requires `OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS`. Existing
installations need this setting too. A credential owner or service operator can
start from a familiar IoT domain name in the server's Python environment.

```sh
python -m oracle.oci_iot_mcp_server.ords_setup --profile FACTORY \
  --iot-domain-name "Phoenix Factory" --compartment-id "<compartment OCID>"
```

Use `--iot-domain-id` instead for a known IoT OCID. The helper checks the IoT
configuration against active IAM domains using signed OCI requests. IAM discovery
starts at the profile's tenancy root. Supply `--iam-compartment-id` for another
scope or `--identity-domain-id` to check a known IAM domain directly. If access is
missing or no unique match is found, ask the IAM administrator for the correct
scope or domain OCID. The helper never tests ORDS credentials against candidates.

Confirm independently with the credential owner that **both the OAuth application
and the ORDS user belong to the displayed issuer**. A matching IAM domain alone
cannot establish that. Cancel if unsure. After confirmation, copy the single
non-secret assignment into the named launch configuration and restart once.
An administrator with an independently verified host can supply it directly.

```text
OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS=idcs-example.identity.oraclecloud.com
```

Use one exact bare hostname per credential set. Lists, wildcards and suffixes
are rejected. A changed host blocks both cached and new tokens until verified
again. The helper runs outside MCP, changes no configuration and reads no ORDS
secrets. Direct Data API tools with an independent bearer and ordinary OCI
operations remain available without this setup.

### Automatic access and command results

- `get_data_api_token`, `get_latest_twin_state`, `validate_twin_readiness`,
  `invoke_raw_command_and_wait`, `get_raw_command_by_request_id`,
  `list_recent_raw_commands_for_twin`, `list_recent_rejected_data_for_twin` and
  `wait_for_twin_update` use the approved issuer and four ORDS credentials.
  They have no `access_token` input. Tokens are cached in memory until expiry,
  scoped to the domain, group, data host, region, issuer and credentials.
  `get_data_api_token` returns a reusable secret. Keep it out of logs and transcripts.
- Recent searches accept limits from 1 to 100. They sort the sampled rows using
  offset-aware RFC 3339 times with full fractional precision. Without a time window
  the sample is at most the larger of 20 and the limit. With a window it is at most
  500. Check `sampled_count`, `unusable_time_count` and `incomplete`. Global service
  ordering is unverified.
- `wait_for_twin_update` requires an RFC 3339 `since` and a positive timeout.
  Each poll scans up to 500 rows. Timeout results describe the last sample and
  flag incomplete scans. The wait starts with polling. Command search starts at
  acceptance. Each request is limited by the remaining budget, but in-flight I/O
  can finish late. A late response cannot establish an on-time observation.
- Both command tools require a nonempty endpoint and accept an optional stable
  `opc_retry_token`. They issue one submission. An uncertain response leaves
  submission unknown. After acceptance, `invoke_raw_command_and_wait` checks one
  bounded sample for possible matches. The service supplies no verified link
  between `opc_request_id` and the ORDS record ID. Delivery remains **unconfirmed**
  even for one similar completed row. `ords_record_id` and its legacy alias
  `request_id` identify a sole candidate when present. Inspect recent commands
  or use `get_raw_command_by_request_id` with the ORDS ID. A refusal means failed
  delivery for that record. Never resend automatically after an uncertain outcome.

## IoT Data API Notes

- These tools target the **OCI Internet of Things Platform Data API**, not the older Oracle Internet of
  Things Cloud Service product.
- Direct Data API tools require `iot_domain_group_short_id` and `iot_domain_short_id`.
- Short IDs must be 1–63 lowercase letters or digits, with optional internal hyphens. Regions must use
  the OCI region format, such as `us-phoenix-1`. Invalid endpoints return an `invalid_input` error
  before an HTTP request is sent.
- Direct list/get raw, snapshot, historized, rejected, and rawCommand helpers also require an
  `access_token` parameter unless the `OCI_IOT_DATA_API_ACCESS_TOKEN` environment variable is set.
- If `region` is omitted, the tools default to the region in the configured OCI profile.
- List-style Data API tools accept optional `query_params` as an object or JSON string and pass them
  through to the API query string.
- ORDS identity hosts must be bare Oracle IAM hostnames, such as
  `idcs-example.identity.oraclecloud.com` or
  `idcs-example.identity.us-phoenix-1.oci.oraclecloud.com`, without a scheme, port, or path.
  This restriction applies when configuring ORDS access and when minting tokens from existing
  domain configuration. Custom identity hosts are rejected.
- Direct Data API and ORDS token requests do not follow HTTP redirects.
- The Data API base URL format is:

```text
https://{iot_domain_group_short_id}.data.iot.{region}.oci.oraclecloud.com/ords/{iot_domain_short_id}/20250531/
```

## Examples

Get digital twin instance content with metadata:

```json
{
  "tool": "get_digital_twin_instance_content",
  "arguments": {
    "digital_twin_instance_id": "ocid1.iotdigitaltwininstance.oc1..example",
    "should_include_metadata": true
  }
}
```

Resolve a domain context and mint a Data API token for operator workflows:

```json
{
  "tool": "get_data_api_token",
  "arguments": {
    "iot_domain_id": "ocid1.iotdomain.oc1..example"
  }
}
```

Explain how a configured twin is wired into OCI IoT:

```json
{
  "tool": "get_twin_platform_context",
  "arguments": {
    "digital_twin_instance_name": "pump-17",
    "iot_domain_id": "ocid1.iotdomain.oc1..example"
  }
}
```

Get the latest observed records for a twin:

```json
{
  "tool": "get_latest_twin_state",
  "arguments": {
    "digital_twin_instance_id": "ocid1.iotdigitaltwininstance.oc1..example"
  }
}
```

Check snapshot availability and observation time.

```json
{
  "tool": "validate_twin_readiness",
  "arguments": {
    "digital_twin_instance_name": "pump-17",
    "iot_domain_id": "ocid1.iotdomain.oc1..example"
  }
}
```

List raw data from the OCI IoT Data API:

```json
{
  "tool": "list_raw_data",
  "arguments": {
    "iot_domain_group_short_id": "example-group",
    "iot_domain_short_id": "example-domain",
    "query_params": {
      "limit": 50
    }
  }
}
```

Submit one command to a test twin and inspect the returned submission evidence.

```json
{
  "tool": "invoke_raw_command_and_wait",
  "arguments": {
    "digital_twin_instance_name": "pump-17",
    "iot_domain_id": "ocid1.iotdomain.oc1..example",
    "request_endpoint": "/commands/status",
    "request_data_format": "JSON",
    "request_data": {
      "includeVersion": true
    }
  }
}
```

## Security

⚠️ **NOTE**: All actions are performed with the permissions of the configured OCI CLI profile or Data API
bearer token. We advise least-privilege IAM setup, secure credential management, safe network practices,
secure logging, and warn against exposing secrets.

## Third-Party APIs

Developers choosing to distribute a binary implementation of this project are responsible for obtaining
and providing all required licenses and copyright notices for the third-party code used in order to
ensure compliance with their respective open source licenses.

## Disclaimer

The optional [offline runtime contracts](OFFLINE-RUNTIME.md) provide local policy
fixtures for target bindings and credential generations. They are not connected
to this server's tools or authentication and do not activate HTTP or OCI access.

The separately selected `--offline-fixture-http --caller-config /private/path/callers.json`
entry mode exposes five synthetic tools over authenticated Streamable HTTP.
It cannot invoke OCI. The caller file is a private mode-0600 JSON mapping from
random ASCII bearer tokens (at least 32 characters) to local caller identifiers.
Tokens belong in that runtime file, never argv, build contexts or tracked examples.
The listener defaults to loopback; container tests may bind internally to
`0.0.0.0` only with host publication on `127.0.0.1`. This mode does not expose
the existing OCI tools. See [fixture limits](OFFLINE-RUNTIME.md#shared-http-fixture).

Users are responsible for their local environment and credential safety. Different language model
selections may yield different results and performance.

## License

Copyright (c) 2025 Oracle and/or its affiliates.

Released under the Universal Permissive License v1.0 as shown at
<https://oss.oracle.com/licenses/upl/>.


## Full-registry shared HTTP (native staging)

The opt-in `--shared-http --caller-config /absolute/private/callers.json
--environment-config /absolute/complete/config.toml --service-identity HASH`
entry point exposes the existing 73 tools through their normal handlers on
loopback. Caller files retain private owner/type/mode validation and bearer,
Host and Origin checks. Ordinary stdio and the previous read-only mode remain
available. Staging these sources does not replace a running service.

The complete upstream token-manager TOML selects `[oci].config_file` and
`resource_profile_name`. Security-token authentication requires directly declared
token/key references; OCI default region comes from that operational profile,
not the manager's session region. Common constructs the signer, then the service
initializes IoT and Identity clients before serving requests. Selection or
credential-file metadata drift refuses dispatch until explicit restart/switch.
There is no watcher or automatic authentication/renewal. The operator maintains
credentials with existing upstream token-manager controls; same-identity refresh
requires one explicit restart to clear signer/client/ORDS caches.

**Full-mode caller authority.** Admit only callers trusted for every exposed
operation, including mutations and reusable bearer retrieval. Separate caller
tokens identify callers and confer the same backend authority. Use the restricted
mode or separate deployments when callers need different permissions.

The environment binding selects the service identity. Normal
handlers retain their selectors, including Data API region. Data API/ORDS inputs
are independent of OCI security-token auth. `get_data_api_token` normally returns
a bearer credential; actual invocation needs specific credential-handling
authority. Full exposure does not authorize calls, writes or token retrieval.
Missing/expired OCI credentials provide bounded token-mgr/restart guidance;
permission/resource errors must not trigger reauthentication.

Host-owned native packaging, promotion, explicit `codex --oracle` selection,
service lifetime and transition approval are documented in the host runtime
README. Verify installed runtime versions separately from this source checkout. Offline tests use synthetic credentials and mocked calls;
they establish no current cloud readiness.
