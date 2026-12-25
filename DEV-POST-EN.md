# My bounty pipeline agent said "ALL GREEN". Its traces showed 6 silent failures it never reported.

*This is a submission for the Sentry Agent Tracing Challenge.*

## What I Built

I run a small bounty pipeline: agents scan challenge boards, build entries,
and report status back to me. The expensive failures in that pipeline are
never crashes. They are **silent** failures — a run that reports green
while nothing actually landed:

1. A task marked `submitted` with no evidence behind it (no gate-check
   pass, no review file, no platform readback).
2. A deadline stored without a timezone, silently assumed to be UTC —
   an 8-hour error against a PST deadline.
3. A source API returning 503, swallowed into an empty list and reported
   as "no new bounties today".
4. The same brief re-summarized on every run, burning tokens for nothing.

So I built **PipelineSilentFailureAuditor**: an agent whose only job is to
audit work that already claims to be done. It scans three pipeline
sources, verifies evidence for every task that claims to be finished,
parses every deadline, and summarizes every brief. Then I traced two
versions of it with Sentry Agent Tracing over the exact same queue:

- **v1, the naive loop** — trusts status fields, swallows tool errors,
  assumes UTC, no summary cache.
- **v2, the fixed loop** — evidence gate, refuses to guess timezones,
  surfaces errors and retries once, content-hash summary cache.

The queue is a synthetic fixture (9 tasks, invented names) whose shapes
mirror the real failure patterns above, including one source that is down
on the first scan attempt. One transparency note: the "model" in this
build is a deterministic local planner (`mock-planner-v1`), so token
counts are length-based estimates, not a hosted-LLM bill. The tracing
shape — `invoke_agent` → `chat` / `execute_tool` siblings, conversation
IDs, token and tool attributes — is exactly what a hosted model would
emit.

## Demo

Run transcript (same queue, both modes; real Sentry events PYTHON-1 and PYTHON-2 were read back in the Sentry UI, with four labelled local evidence renders in screenshots/01-04):

```text
$ python3 agent/pipeline_auditor.py --mode both
[v1] verdict: ALL GREEN (naive: status fields trusted)
[v1] tasks=6 tool_calls=15 broken=1 model_calls=7 tokens_in=146 tokens_out=147 wasted=45 caught=0 missed=3
[v2] verdict: 6 silent failures caught
[v2] tasks=9 tool_calls=22 broken=1 model_calls=8 tokens_in=166 tokens_out=169 wasted=0 caught=6 missed=0
```

Reproduce it yourself:

```bash
pip install -r agent/requirements.txt
read -rsp 'Sentry DSN (hidden): ' SENTRY_DSN && echo && export SENTRY_DSN SENTRY_ENV=challenge  # never type the DSN into shell history
python3 agent/pipeline_auditor.py --mode both; unset SENTRY_DSN SENTRY_ENV
python3 -m unittest discover -s tests -v
```

Without `SENTRY_DSN` the same code runs against a local capture transport
and writes the exact span envelopes to `traces/` — useful for CI, and it
never pretends data reached Sentry.

## Code

The whole agent is one file,
`agent/pipeline_auditor.py` (999 lines): tools, the v1/v2 loop, and the
manual Sentry instrumentation. Fixture in `agent/fixture_queue.json`,
tests in `tests/` (61 tests, stdlib unittest, including
malformed-input cases: unknown timezone, unparseable deadline,
non-dict evidence, status synonyms dodging the evidence gate,
duplicate/padded sources double-counting or scanning nothing).

## How I Traced My Agent with Sentry

Manual instrumentation with `sentry-sdk` 3.1.0, because the agent is a
plain Python loop with no framework adapter to lean on:

```python
sentry_sdk.init(dsn=os.environ["SENTRY_DSN"], traces_sample_rate=1.0, environment="challenge")  # + delivery-tracking transport in the real file
sentry_sdk.new_trace()  # one trace per audit run; v1/v2 never merge
sentry_sdk.get_current_scope().set_conversation_id(f"pipeline-audit-{mode}")

with start_span(name=f"invoke_agent {AGENT_NAME}", attributes={
    "sentry.op": "gen_ai.invoke_agent",
    "gen_ai.operation.name": "invoke_agent",
    "gen_ai.agent.name": AGENT_NAME,
    "gen_ai.conversation.id": conversation_id,
    "audit.mode": mode,
}) as root:
    # every model call:  chat mock-planner-v1        (gen_ai.chat)
    # every tool call:   execute_tool scan_queue     (gen_ai.execute_tool)
    ...
    root.set_attribute("audit.silent_failures_caught", caught)
    root.set_attribute("audit.silent_failures_missed", missed)
```

Three decisions mattered:

- **Model and tool spans are siblings** under `invoke_agent`, so model
  latency never includes tool execution and vice versa.
- **Tool arguments and results go on the span**
  (`gen_ai.tool.call.arguments` / `gen_ai.tool.call.result`), including
  the evidence triple `{gate_check_pass, recheck_file, platform_readback}`
  and the deadline parse result. That is what makes a silent failure
  *visible* instead of merely countable.
- **The verdict goes on the root span** (`audit.verdict`,
  `audit.silent_failures_caught/missed`, plus run totals and the final
  `gen_ai.output.messages`), so the Agents list itself shows
  "ALL GREEN" next to a trace that contains an errored tool span. That
  contradiction is the whole point of this submission.
- **The errored span carries the why.** The failed `scan_queue` span sets
  `error.type` and `sentry.status.message` (the 503 text) before
  re-raising, so the waterfall shows the reason, not just a red bar.
  Every tool span also carries `gen_ai.tool.description` and a unique
  `gen_ai.tool.call.id`; every `chat` span carries
  `gen_ai.response.model`, `gen_ai.usage.total_tokens` and finish
  reasons; the root carries system instructions, tool definitions and
  the input message, so the Conversation view replays the whole audit.

Evidence renders for `pipeline-audit-v1` and `pipeline-audit-v2` are in the Traces and Screenshots section below (real events PYTHON-1 / PYTHON-2 read back in the UI; renders are labelled local, not UI screenshots).

## What the Traces Showed

Same queue, same fixture, two traces. Run numbers (identical in the local capture and the Sentry readback):

| Metric | v1 naive | v2 fixed |
| --- | ---: | ---: |
| Tasks actually seen | 6 of 9 | 9 of 9 |
| Tool calls | 15 | 22 |
| Broken tool calls | 1 | 1 |
| Model calls | 7 | 8 |
| Tokens in / out (est.) | 146 / 147 | 166 / 169 |
| Wasted tokens (duplicate summaries) | 45 | 0 |
| Silent failures caught | 0 | 6 |
| Silent failures missed (visible) | 3 | 0 |
| Verdict reported | **ALL GREEN** | 6 caught |
| Root-span latency / model cost (local) | 21.4 ms (~20 ms) / $0.00 USD | 20.2 ms (~20 ms) / $0.00 USD |

Latency measured from the two `invoke_agent` root segments in `traces/captured-spans.json` (end-start: v1 21.4 ms, v2 20.2 ms; local mock, not hosted-LLM latency).

### 1. The green run contained an errored span

v1's trace has an `execute_tool scan_queue` span with status `error`
(`board_api`, attempt 1, simulated 503). The agent caught the exception,
converted it to an empty list, and reported ALL GREEN. Nothing in the
agent's own output mentioned the outage — but the span kept the error
status, the arguments, and the source name. Three of the nine tasks lived
behind that dead source, including two more silent failures v1 never even
saw. **The trace knew; the agent didn't say.**

### 2. "Submitted" is a claim, not evidence

The `check_evidence` spans show task T-02 claiming `submitted` with
`{gate_check_pass: false, recheck_file: false, platform_readback: false}`.
v1 trusted the status field and moved on. v2's evidence gate flags any
`submitted`/`done` task whose evidence triple is incomplete — that caught
T-02, T-04 (readback missing), and T-05 (gate-check missing).

### 3. A missing timezone is an 8-hour lie

T-03 and T-05 carry deadlines with no timezone. v1's `parse_deadline`
span result shows `assumed_tz: "UTC"` — a silent guess. Against a PST
deadline that guess moves the cutoff by 8 hours, in the direction that
makes you late. v2 refuses to guess: the span carries
`error.type: AmbiguousDeadline` and the task is flagged for a human.

### 4. Duplicate briefs burned tokens quietly

Three tasks carry the identical brief text. v1 summarized it three times
(45 wasted tokens in this small fixture; the pattern is what matters, not
the count). v2 keys summaries by content hash, so duplicates cost zero
model calls — visible in the trace as *missing* `chat` spans, which is
exactly the kind of absence you can only confirm with tracing.

### What v2 does instead

- Evidence gate: `submitted`/`done` requires gate-check pass + review
  file + platform readback, all three, or it is flagged.
- No timezone, no guess: ambiguous deadlines are surfaced, never assumed.
- Tool errors are findings, not empty lists; one retry, then escalate.
- Summaries are cached by content hash; duplicates never reach the model.

## Traces and Screenshots

Evidence images (four local renders, each labelled NOT a Sentry UI screenshot; real events PYTHON-1/PYTHON-2 were read back in the live UI):
1. Agents overview — both runs, tokens and tool calls per run.
2. v1 trace waterfall — ALL GREEN root, errored `scan_queue` span inside.
3. v2 trace waterfall — retry, evidence flags, `AmbiguousDeadline`.
4. Conversation view — `pipeline-audit-v1` vs `pipeline-audit-v2`.

Local preview (captured span envelopes rendered offline, **not** Sentry
UI): `screenshots/local-trace-waterfall.svg` — 54 spans across 2 traces
(2 `invoke_agent`, 15 `chat`, 37 `execute_tool`, 2 errored).

## Bonus

- **Conversations:** each run sets a conversation ID
  (`pipeline-audit-v1` / `pipeline-audit-v2`), so the two audits replay
  side by side in the Conversation view.
- **Broken tool calls:** 1 per run (`scan_queue` → `board_api` 503). In
  v1 it is swallowed and invisible in the report; in v2 it is surfaced,
  retried, and recovers 3 tasks.
- **Wasted tokens:** 45 in v1 from duplicate-brief summaries, 0 in v2
  after content-hash caching.

### The auditor had a silent failure of its own

Hardening this before submission, I fed the auditor malformed queue rows
— an unknown timezone (`Mars/Olympus`), an unparseable deadline, evidence
stored as the string `"yes"`. Both versions crashed. One bad row killing
the whole audit, with no report at all, is exactly the failure class this
agent exists to catch, and my own code had it. The fix: deadline parsing
never raises (missing/unknown timezone is a finding, IANA names go
through `zoneinfo` so DST is the tz database's problem, not a guess),
malformed evidence counts as no evidence, and missing task fields degrade
to `unknown` instead of `KeyError`. A later pass found quieter dodges of the same kind — `completed`/
`finished`/`submitted.` slipping past the evidence gate, a source
listed twice double-counting findings, a padded source name scanning
nothing in silence, and explicit offsets like `+08:00` flagged as
unknown timezones. Those cases are now tests too, and the
v1/v2 numbers above did not move — the fixture was never the hard part;
the rows you did not plan for are.

## Limitations

- The model is a deterministic local planner, so token numbers are
  estimates and there is no real model latency or tool-choice behavior
  in these traces. Wiring a hosted model changes the `chat` spans, not
  the audit logic.
- The queue is a synthetic fixture. The failure *shapes* are real; the
  counts (6 caught, 45 wasted tokens) are fixture-sized, not production
  measurements.
- Timezone abbreviations use fixed offsets (`CST` means China Standard
  Time here — an abbreviation that also means US Central is itself an
  ambiguity worth flagging). IANA names avoid the problem entirely.
- The retry policy is deliberately minimal: surface, retry once,
  escalate. A production version would back off and page a human.

The lesson I am keeping: for agents that report status, the dangerous
output is not an exception — it is a confident green checkmark. Tracing
did not just show me latency and tokens; it showed me the exact spans
where my agent decided not to tell me something.
