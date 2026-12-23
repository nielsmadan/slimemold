# Daily usage fixture

`slimemold.usage_fixture` is a fixture-only producer and independent saved-report reader. It is not a CLI, scheduler, production reader, admission mechanism or deployment. Its inputs, label sets, scope identity, bindings and reader are synthetic. It must not be pointed at real harness data.

A refresh selects yesterday in Europe/Berlin from an explicit aware clock and invokes the supplied reader once with a byte budget and deadline. It admits unfiltered `usage_daily` v1 documents only for that day and zone. Explicit source refusal or an excluded ID refuses the whole batch; a source marked incomplete is partial instead. The refresh invalidates the old report before invoking the reader, so interruption or refusal cannot expose its rows. Only allowlisted labels, aggregate counts and fixed status codes enter the saved report. Exact attested incremental events are deduplicated; conflicting events and ambiguous counters are omitted with partial coverage. Absent components remain null, measured zeros remain zero, and no price is computed.

A read makes no collection attempt. A paused or refused scope and a changed scope identity suppress previously saved rows. Missing or invalid state produces a fixed status without creating state; stale and incomplete are separate warnings. Retention covers only the trailing 30 closed Berlin calendar dates, without filling missed days.

The fixture reader contract passes a deadline and enforces a response byte limit after return; it does not interrupt a blocking reader or enforce how many bytes the reader allocates. The tests use fakes, not a real source or a hard timeout mechanism. A future production path needs independent source admission, isolation and enforcement before use.
