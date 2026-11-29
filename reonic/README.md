# reonic: the engine and the speech relay

Python 3, standard-library HTTP server. Start with the main README's [Setup](../README.md#setup).

| File | What it is |
|---|---|
| `demo_server.py` | The engine's HTTP server: every `/api/...` route, the planner page `/reonic-ui`, the office page `/handoff/<visit>` |
| `pipeline.py` | The Gemini calls: photo check at capture, full photo triage and slot sorting, facts from the conversation |
| `constraints.py` | Cross-checks in code: photos against words, old meter cabinet, asbestos roof, access rules, the leave check |
| `visit_state.py` | One record per visit with a revision number |
| `schema.py` | Loads and validates a checklist in Reonic's format |
| `stt_relay.py` | The speech relay for the app: speech to text (Gemini), lookups (Tavily), the spoken voice (Gradium) |
| `partners.py` | Gemini status, Gradium, Tavily, ClickHouse and Vonage calls, and the honest status page |
| `live_gate.py` | The fast yes or no gate for Live Mode frames |
| `listener/` | The conversation listener: claims and measurements from what was said, cross-checked against photos |
| `connectors.py` | Gmail and WhatsApp Business importers (offline tests only) |
| `confidence.py`, `range_choice.py`, `building_context.py` | Confidence per answer, number ranges to checklist options, notes about the house before the visit |
| `bench.py`, `baseline.py`, `bench_v*.json`, `failure_map.py`, `schema_conformance_diff.py`, `prefilm_gate.py` | Development benches and checks; the `bench_v3*` runs were tuned on, read them as development runs |
| `sofa_test.py`, `fast_nudge_v2_merged.py` | Earlier prototypes kept for reference (access clearance, the photo prompt) |
| `set_keys.py` | Writes your own keys into a local `.env` (never committed) |
| `web/`, `tests/`, `holdout/`, `detection_eval/` | See the README in each |
