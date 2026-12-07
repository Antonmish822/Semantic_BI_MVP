# Employee Cards Without Policy Implementation Plan

**Goal:** Published employee queries work against the dashboard RDF repository without a policy JSON, separate snapshot, read-only projection credentials or a manually copied projection ID.

**Architecture:** Keep the existing compiled query shapes and identity checks. Derive a repository context from RDF_URL, GRAPHDB_REPOSITORY and GRAPH_PREFIX, reconstruct scoped SELECTs, and use the bounded transport with the ordinary RDF credentials (optional for an anonymous database). Automatically pin repository and graph prefix in each release. Preserve the legacy projection mode when explicitly configured and valid; it is no longer required.

**Authorized change:** User explicitly requested cards in any projection without policy. Synthetic and safe SELECT flags continue to apply to public MCP tools; private card sources use their existing service authentication and query/employee validation.

## Tasks

- [x] Add failing tests for no-policy prepare and execute with synthetic mode on and off, main RDF transport, graph-prefix isolation and automatic view fingerprint.
- [x] Add automatic repository context and bounded ordinary RDF connection support.
- [x] Scope aggregate and detail query generation to the configured graphs, preserve versions and source compatibility.
- [x] Enable the viewer without a manually configured fingerprint for repository sources.
- [x] Update documentation and verify backend, frontend and Compose.

## Review and verification

- Raw entity graphs may not store rdf:type. Repository aggregates validate query classes structurally, scope each property triple by exactly one subject class to activity:/lead:/deal:/user: entity graphs, and do not demand stored type triples. This also separates Lead and Deal for assignedTo. Explicit ambiguous subject types are rejected.
- Context derivation strips comments consistently with the compiler, including grouped templates.
- Legacy explicitly configured projection sources keep their contract. Changing scope does not migrate an old release implicitly.
- Fresh verification: 154 backend tests passed, 16 browser tests passed (including frontend build), Compose config and git diff whitespace check passed. All query tests used isolated fixtures and fake transports; no live CRM queries or .env changes.
