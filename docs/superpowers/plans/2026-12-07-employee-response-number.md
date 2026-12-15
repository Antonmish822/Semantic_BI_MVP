# Employee Response Number With Configurable Period

**Goal:** A published employee query supplies average first reaction in calendar minutes plus cohort/sample/unanswered counts to Number blocks for any chosen period.

**Architecture:** Add a checked scalar query family using a per-lead MIN and an outer AVG of GraphDB asMillis(duration)/60000. Resolve the saved employee's identity as for detail sources. Reconstruct the query with canonical employee and runtime UTC boundaries; use ordinary repository connection without policy. The TTL source binds date_from/date_to to a rolling lastDays period or an absolute start/end interval. Pin bindings in the release; deduplicate by query and period.

**Semantics:** Leads assigned to the employee and created in [start,end). First bindingLead activity at/after creation and before min(end,read-time). Mean only for answered leads. Unanswered leads counted separately. Empty sample is null, actual immediate response is zero. Duplicate activity links do not reweight a lead; ambiguous creation dates excluded. No working calendar or coverage requirement for this observed metric.

## Tasks

- [x] Failing tests for metric compilation, time arithmetic, employee and graph isolation, no response vs zero, and period boundaries.
- [x] Safe scalar source compiler/transport contract with nullable average and integer counts.
- [x] TTL rolling/absolute period bindings, independently pinned source instances, activation revalidation.
- [x] Number minutes formatting and per-block empty handling; shared source/period execution.
- [x] Agent hints, example published query and complete TTL, documentation.
- [x] Backend and browser verification plus focused review.

## Verification

Full backend suite: 162 tests passed. Browser suite: 16 tests passed, including frontend build, minute units, real zero and missing scalar. Final contract validation subset: 15 tests passed. Compose config and git diff whitespace check passed. Fresh review found no important issues and independently checked canonical IRI, start/end boundaries, future activities and scope-changing mutations. Native GraphDB time function is emulated in RDFLib tests; real GraphDB was not queried.

Ruling: Use a checked query recipe for this aggregate family rather than accept arbitrary nested AVG SPARQL. This establishes first-activity semantics and prevents changed source scope. Period values remain runtime inputs; changing them in TTL requires a new release. Saved query text remains reusable for different periods.

## Compatibility follow-up

The saved executed form with NOW-minus-duration boundaries and simultaneous canonical employee VALUES plus surname GRAPH is accepted after structural validation. An explicit period_origin=query warning says that TTL boundaries replace the query's embedded period. Exactly one period declaration is required. Query records/IDs are not rewritten. Comment markers do not suppress the warning. Missing catalog entries and invalid/unsupported scopes have separate user-facing messages.

Verification: 30 response/release/private-API tests and 16 browser tests passed; the exact reported published query compiled offline without reading CRM. Focused review found no important issues; its comment-marker warning issue was fixed and all 6 metric tests passed again. Updated local services were rebuilt.

**Reference:** GraphDB time functions `ofn:asMillis` accepts a duration and preserves fractional minutes after division by 60000. https://graphdb.ontotext.com/documentation/10.8/sparql-ext-functions-reference.html
