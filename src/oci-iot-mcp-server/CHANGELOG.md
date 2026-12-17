# Changelog

## Unreleased

### Breaking Changes

- Automatic ORDS access now requires one exact operator-approved issuer in `OCI_IOT_ORDS_ALLOWED_IDENTITY_HOSTS` per launch configuration. Run the [operator setup helper](README.md#approve-one-issuer-per-launch-configuration) or configure an independently verified host and restart. Direct bearer tools and OCI-only reads remain available.
- Command submission requires a nonempty endpoint and consistent write selectors. The combined tool returns unconfirmed candidate IDs instead of attributing delivery to a similar record. Check `submission` and `delivery` before taking action. Snapshot waits require `since` in discovery. Both waits reject nonpositive timeouts.
- Ordinary launch explicitly selects stdio. Unknown or conflicting mode flags stop startup. Shared full-mode profiles must declare their key and security token directly.

- Shared read-only mode now requires absolute OCI config, key, and security-token paths; relative and tilde-style paths fail before authentication.
- `auto` selects session-token auth only when `security_token_file` is declared directly in the selected profile; a token inherited from `[DEFAULT]` now selects API-key auth. An explicitly selected session-token profile must declare its own token file, and an invalid declared token fails closed instead of falling back to API-key auth.
- OKE and delegation authentication reject simultaneous token-file and inline-token inputs. OKE no longer gives the inline token precedence.

### Added

- Add opt-in, domain-scoped `--explore-domain` and `--read-only-domain` stdio modes. Both expose DTDL model discovery and directed twin paths. The five-tool mode also offers active inventory, modeled measurements with observation times and configuration checks. Existing full and HTTP catalogs are unchanged.

- Add operator-guided IAM issuer discovery, domain readiness guidance and MCP effect hints. Expose page metadata on domain, group and work-request lists through `include_page_info`.
- Preserve ETags, provisioning request IDs, work progress, domain settings and model associations. Report sampled counts and partial data sources. Readiness distinguishes token reuse, available observations and current reporting.

- Add `list_digital_twin_instances_page` to return one SDK page with continuation and request metadata.

- Add opt-in full-registry shared HTTP with loopback bearer/Host/Origin checks, authenticated service binding, initialized Common OCI context and auth drift refusal. Native service staging is separate from deployment; owner refresh requires an explicit restart.

- Add an authenticated shared HTTP read-only mode with policy-bound IoT domain and digital-twin model GET access.

- Add an explicitly selected offline HTTP fixture with five synthetic tools, bearer caller authentication, session-bound handles and loopback Host/Origin checks. Existing stdio and OCI tool paths remain unchanged.

- Add disconnected target-binding and credential-generation contracts for a future shared runtime, with offline fixtures; no HTTP activation, credential reader or OCI provider is included.

- Add read-only Flow Runtime tools for one bounded list page, full SDK runtime metadata, and the complete SDK-decoded flow document with its own ETag. Return explicit success/error envelopes and selected response metadata; document sensitive output and managed-editor evidence boundaries.

### Changed

- The `get_latest_twin_state` tool description now states that it examines up to 20 returned records per collection.

- Clarify which instance reader to use for a complete model lookup and how to follow its continuation token.

- Direct current telemetry lookups to twin content with metadata and explain how to report missing readings and observation times. The twin content tool now gives that guidance directly and distinguishes last heard from observation time.

- Document the immutable Moon lock and repository setup for development.

- Use `oracle-mcp-common` for OCI credential resolution, retaining IoT's existing eight authentication modes and deprecated `OCI_IOT_*` aliases. Canonical `OCI_MCP_*` settings take precedence, and conflicting inline/path delegation or OKE token inputs now fail closed.
- Use published `oracle-mcp-common` 0.3.x for local development and installed distributions with FastMCP 4.2.2.
- Document current and legacy IoT domain group types, the active digital-twin restriction on IoT domain deletion, and the compatible additive minor-model upgrade workflow. Model downgrades are unsupported.

### Fixed

- Verify configured twin links before resolving DTDL details. Keep search and definition coverage separate when reads are slow. Suppress earlier evidence on access loss and report restricted read timing without identifiers.
- Limit modeled readings to one bounded content request. Distinguish timeouts, invalid or empty content and missing observation times. Existing tool names, selectors and retry settings are unchanged.

- Use the dated Data API routes for direct reads. Order records by full-precision instants, enforce polling budgets, bound inventory scans and resolve short IDs from domain details.
- Validate data-access settings and raw command formats before mutation. Preserve accepted submissions across failed searches and prevent automatic command replay.

- `wait_for_twin_update` now detects observations after the cursor even when they differ only beyond microsecond precision.

- Select snapshot and historized records in `get_latest_twin_state` by their observation time, accounting for UTC offsets and fractional seconds. Report a null observation time when none is available.

- Resolve friendly domain names/short IDs and twin names across SDK pages instead of claiming absence or uniqueness from the first page. Lookup requests 100 rows per page, bounded by 100 pages or 10,000 returned rows; incomplete or repeated-token scans fail with `incomplete_lookup` and OCID retry guidance. Additional list calls add latency. Ambiguity may return early with only the first two distinct matching candidates; public list-tool shapes are unchanged.

### Security

- Enforce issuer approval before ORDS credential and cache access. Scope tokens to the resolved target, clear stale client selection on file changes and keep payloads and response bodies out of affected errors.
- Keep restricted SDK reads serialized off the event loop and fail closed on session replacement or credential drift.

- Apply the upstream Data API endpoint checks and explicit redirect refusal to shared workflow collection requests.

- Require PyJWT 2.15.1 or newer and urllib3 2.8.0 or newer to address published security advisories. The PyJWT shared-options advisory has no patched release listed; upgrading does not establish that it is resolved.

## 1.1.0

### Security

- Validate Data API short IDs, regions, and request hosts before sending bearer tokens. Restrict ORDS token minting and configuration to Oracle IAM identity-domain hosts, and explicitly disable redirects on these credential-bearing requests.

### Changed

- Updated the MCP server to FastMCP 4.2.2. The IoT Data API still uses its own HTTP client.
- Updated locked `dnspython` to 2.9.2.

## 1.0.3

### Security

- Updated locked multidict to 6.9.1; updated locked AnyIO to 4.15.1; updated locked `PyJWT` to 2.15.1 and `urllib3` to 2.8.0; updated `cryptography` to 50.0.2 to prevent PKCS#7 EnvelopedData decryption from exposing a Bleichenbacher oracle through distinguishable errors and timing (CVE-2026-69247).

## 1.0.2

### Changed

- Excluded development artifacts, local configuration, and container build files from source-distribution packages.

## 1.0.1

### Changed

- Updated dependency locks for FastMCP 3.4.5, OCI SDK 2.182.1, and refreshed authentication-related transitive packages.
