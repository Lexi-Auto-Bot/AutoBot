# AutoBot implementation and release review

**Release decision — hold production rollout.** The code and local test results are available for review. The live Render runtime, Atlas topology, production backup and Telegram behavior remain unverified. The new design trades more database activity and CPU for durable acceptance and recovery. The local measurements show real reply latency regressions.

## Versions and scope

The original main commit was [de12373077641aa24030cf487111616bf3ad85a8](https://github.com/Lexi-Auto-Bot/AutoBot/commit/de12373077641aa24030cf487111616bf3ad85a8). A verified Git bundle and branch rollback/autobot-de12373 preserve that source. [e359f98ce4f080029075084496e3aecd30b764b9](https://github.com/Lexi-Auto-Bot/AutoBot/commit/e359f98ce4f080029075084496e3aecd30b764b9) contains the application tested here. The following documentation commit also extends the benchmark harness deadline from 45 to 300 seconds. No application timeout changed in that step.

The previous Python runtime was unspecified. CPython 3.15.3 was used for both local environments. The release uses the normal GIL build. The original ranges resolved locally to Flask 3.1.3, PyMongo 4.20.3, Requests 2.34.2 and Gunicorn 23.0.0. The new lock retains the first three and upgrades Gunicorn to 27.0.1. All 15 Linux production dependencies are pinned in requirements.txt. No direct dependencies were removed. A clean binary-only install, imports and dependency check passed. PyPI's per-version vulnerability data returned no active advisories for these pins at check time. The independent pip-audit run failed TLS certificate verification. Recheck in trusted CI before deployment.

## Source inspection and changes

All five original files were reviewed. The original repository contained no tests, CI definition or runtime pin. No additional command aliases, callback pages, native picker, album workflow or Rich Message handler were present. The original secret-based route, private-chat restriction, admin environment keys, command names and existing setting keys remain.

| Original finding | Implementation and verification |
| --- | --- |
| Both entry points ran Flask's development server despite installing Gunicorn. Imports performed database I/O. Initial connection failures persisted for process life. Health exposed configuration, reported stale state and returned HTTP 200 on failure. | Gunicorn worker hooks initialize after fork, retry startup, elect one dispatcher and close clients. Health pings MongoDB and returns a minimal 200 or 503. Real local HTTP startup, duplicate requests, termination and leader transfer were tested. |
| Empty configuration could accept an empty secret. Malformed JSON became an empty update. Exceptions still produced HTTP success. The webhook processed slow operations inline without deduplication. | Reject absent configuration, bad headers, oversized bodies and malformed supported updates. A majority-write inbox keyed by update ID precedes success. Duplicate acceptance checks majority visibility. Claimed work uses expiring fenced leases. Unsupported update categories and group messages remain outside handler scope. |
| Requests shared mutable session state across threads. Exceptions could log credential-bearing paths. Telegram errors were collapsed into generic failures. | Per-worker pooled sessions, no automatic POST retries or redirects, connect/read deadlines, sanitized reason codes, exponential jitter for temporary errors and conservative treatment of ambiguous sends. Requests has no independently configured write timeout. |
| Only the broadcast path retried FloodWait. It capped the delay at 30 seconds, retried once and could count a waiting user as failed. | Shared rate limiter and durable retry deadlines for all API operations. Unknown scope pauses the entire bot. A restart reloads the deadline. Waiting jobs release their worker. No paid delivery. |
| Approvals ran before using a temporary contact ID. Failed sends were invisible. Already-processed requests had no reliable outcome check. | Known private users get post-approval delivery. New users can receive an early message within the temporary contact window. Approval and delivery are independent checkpoints. Ambiguous approvals can use getChatMember to confirm membership, which cannot prove which admin acted. |
| Any nonempty text was treated as a command during broadcast input. Volatile setup state could consume other commands or vanish. Cancellation only affected the prompt. | Recognized commands take priority. Owner state, message ordering guards, expiry, resets, registration and durable job creation use atomic writes or transactions. During an in-flight cancellation the actual result is counted before the report. |
| Broadcasts loaded every ID, used synchronous fixed sleeps, lacked checkpoints and sent separate status and report messages. | Snapshot transaction, 256-ID pages, one bulk lane, per-recipient flight marker and cursor, separate outcome counts, editable report and independent interactive lanes. Confirmed blocked/deactivated users retain the original removal policy. |
| Saved copy operations omitted inline keyboards. Template rendering discarded native entities. Missing sources had no reconstruction path. Animations could be treated as documents. | Preserve keyboards and file IDs, prefer animation over document, rebase UTF-16 offsets, escape interpolated names and rebuild only on confirmed missing sources. Custom content bypasses the internal HTML card formatter. No new buttons. |
| Chat-action threads could run indefinitely after failures. Obsolete UI was never cleaned. Resets could report success while offline. | At most one delayed action for a slow stats request. No refresh threads. Cleanup follows successful replies and excludes template and broadcast inputs. Resets and response plans commit together. |
| Registration used separate delete and upsert operations. Stats updates could be lost. Naive UTC APIs were deprecated. | Atomic registration with fixed 365-day retention, timezone-aware timestamps, transactional counters and exact indexed counts. Existing users, settings and stats remain readable. Active or unresolved jobs have no TTL. |

## Repository inventory

| Files | Purpose |
| --- | --- |
| README.md, IMPLEMENTATION.md | Operator guide and release evidence |
| .gitignore, .python-version, requirements.txt, render.yaml, gunicorn.conf.py | Local exclusions, runtime, dependencies, Free plan and WSGI configuration |
| main.py, bot.py, settings.py, service.py | Launch, authenticated ingestion, configuration, worker lifecycle |
| storage.py, telegram.py, engine.py, broadcast.py, messages.py | Claims, transport, handlers, delivery and formatting |
| tests/__init__.py, tests/local.py, tests/benchmark.py | Test package, disposable replica set and benchmark |
| tests/test_original.py, tests/test_engine.py, tests/test_messages.py, tests/test_service.py, tests/test_volume.py, tests/test_web.py | Original characterization, workflows, content, deployment, scale and HTTP tests |

## Automated evidence

32 passing tests include four original-code characterization tests. MongoDB 7.0.26 ran in a disposable single-member replica set. A 10,000-user snapshot enumerated all IDs. Explain reported 10,000 keys and zero fetched user documents. Claim and page lookups each examined one key and one document. Concurrent HTTP requests produced four durable records for sixteen requests with four distinct IDs. A blocked broadcast copy did not block a join or cancellation. Simulated delivery exercised 1, 10, 100, 1,000, 10,000 and 50,000 sequential recipients with a virtual store. The large simulation measures Python loop allocations only. It does not perform 50,000 MongoDB writes or Telegram calls.

Controlled clocks verified consecutive 1, 10, 30, 60, 300, 3,600 and 86,400 second waits and restart boundaries. Tests covered approval, welcome, copy and report-edit throttling, cancellation, a subsequent connect failure, uncertain send recovery, blocked users, missing permissions, expiry, cleanup ordering, menu authorization and a missing saved source. Eleven-hour or day-long wall-clock soaks were not performed.

## Local benchmark

The final paired run used the same host, CPython version, local replica set and simulated 3 ms Telegram replies. Each revision processed 100 starts, 100 joins and a 100-recipient photo broadcast. The handler benchmark measures acceptance and completion separately. Original acknowledgement follows processing. Candidate acknowledgement follows the inbox write. Reply timing includes the fake transport. The harness drains lanes serially, without HTTP transit or a background cleanup drain. Initial memory is the Python harness RSS after warm imports and index checks, excluding mongod and the Gunicorn master. The original loader includes Git source loading. Initialization is not Render cold-start time.

| Metric | Original | Candidate | Change |
| --- | ---: | ---: | ---: |
| Warm initialization, ms | 27.39 | 203.03 | +641.3% |
| Initial RSS, KiB | 53,524 | 50,420 | −5.8% |
| Peak RSS, KiB | 53,596 | 50,872 | −5.1% |
| RSS growth, KiB | 72 | 452 | +380 KiB |
| CPU seconds, all phases | 1.268 | 3.825 | +201.8% |
| CPU time / wall time, one core | 12.6% | 21.7% | +9.1 points |
| Start acceptance median, ms | 12.270 | 2.571 | −79.0% |
| Join acceptance median, ms | 17.353 | 2.699 | −84.4% |
| Start reply median / p95 / p99, ms | 7.388 / 17.547 / 19.959 | 29.209 / 61.692 / 178.500 | median +295.4% |
| Approval median / p95 / p99, ms | 7.652 / 26.282 / 43.734 | 34.937 / 69.214 / 90.413 | median +356.6% |
| Broadcast duration, seconds | 5.652 | 5.484 | −3.0% |
| Broadcast recipients per second | 17.69 | 18.24 | +3.1% |
| Simulated API calls, start / join / bulk | 200 / 100 / 105 | 100 / 100 / 103 | −25.2% total |
| MongoDB commands, start / join / bulk | 400 / 300 / 8 | 1,209 / 1,000 / 258 | +248.4% total |
| Mean DB command ms, start / join / bulk | 3.22 / 4.59 / 4.79 | 3.97 / 2.93 / 6.53 | mixed |

Timing varied substantially across runs. A previous run hit the benchmark's 45-second bulk cutoff under contention. The final paired rerun completed after the harness deadline was extended. These are single-run observations. Many extra database operations pay for flight markers, acknowledgement, atomic counters, cancellation and cleanup. No live bandwidth, production capacity ceiling, long-duration memory slope or API error rate was measured. The successful synthetic timing workload injected no failures. Failure injection was tested separately.

## Live verification and limitations

| Feature | Local result | Candidate live result |
| --- | --- | --- |
| /start, /setstart, /default | Welcome snapshot, save, fallback and reset passed | Unverified |
| /joinmessage, /empty | Save, isolated reset, temporary and known-user delivery passed | Unverified |
| /broadcast, /cancel | Snapshot, text, keyboard, cancellation, mixed outcomes and report ID passed | Unverified |
| /stats and authorization | Exact counts, registration and owner checks passed | Unverified |
| Join approval and media | API simulations, entities and eight supported media branches passed | Unverified |
| Restart, database and health | Local replica set, recovery and Gunicorn passed | Render and Atlas unverified |

**Deployment mismatch found during live testing.** After sign-in, the approved bot answered /start with a GIF, personalized welcome and About button. The owner /stats command returned JOINBOT • LIVE STATISTICS and reported a connected database. Its command menu also showed /settings, /pbroadcast and /commands. Neither the baseline nor this candidate implements those three commands. This is evidence of different running behavior. It does not identify the deployed source. These two checks apply only to the live bot. No broadcast, reset or setting change was performed. Normal command use may update activity counters. Before merging, identify the actual production repository, deployment commit and settings schema, preserve the extra handlers and repeat tests on an isolated deployment. GitHub had no baseline deployment status or workflow evidence. Public repository contents cannot establish which revision or Python build is serving traffic.

One service and one database per token are assumed. Ordering uses a short owner reorder window and rejects stale input. Arbitrarily delayed messages cannot always be reconstructed. Deduplication receipts normally expire after seven days. Snapshot creation must fit MongoDB transaction limits. A simultaneous process or database failure before recording an API result can leave an unresolved send. An unrecorded cooldown cannot survive that failure. Never promise exactly-once delivery. Keep unresolved jobs private for reconciliation. Do not expose the database or log full records.

No ASGI migration, asynchronous driver rewrite, cache of mutable settings, parallel recipient fan-out, Redis, new paid resources, paid Telegram mode or artificial wake traffic was introduced. The measurements do not establish a safe advantage for those changes. Free hosting can sleep. No CI workflow existed. Local checks do not establish compatibility with every Atlas tier, Telegram rendering or Render limits.

## Release and rollback

1. Verify the target service, actual branch, runtime overrides, HTTPS origin, owner IDs and bot identity privately. Verify a current restorable Atlas snapshot and test restoring it to an isolated database. Confirm transaction support, storage headroom, existing TTL name and duration. Check for collection name conflicts with jobs, flows, pages and runtime.
2. Stage on an approved isolated bot and database. Verify permissions, the returned webhook URL and allowed updates, startup logs, health, all commands, native formatting, cleanup, cancellation and restart recovery. Restrict recipients to approved accounts and restore test settings. Avoid attaching two webhook endpoints to one token.
3. Review slower replies and CPU cost against the actual tier. Drain existing broadcasts and setup before a controlled rollout. Confirm the deployed Git SHA, Python version, database ping, dispatcher acquisition, webhook registration and a private smoke test. Never drop pending updates.
4. On a critical regression, stop new dispatch, preserve the database and inspect pending work. Drain or reconcile accepted jobs with a compatible worker first, since the old bot cannot consume this queue. Restore Render's prior known-good deploy or revert the release through Git to the rollback branch contents. Recheck webhook, health and commands. Preserve additive collections, unresolved records and newer user activity. Never restore a stale database over live data as a routine code rollback. The source bundle was verified. A live rollback was not exercised.

Reference documentation covers [Python releases](https://www.python.org/downloads/), [Render Python selection](https://render.com/docs/python-version), [Free service limits](https://render.com/docs/free), [Telegram join requests](https://core.telegram.org/bots/api#chatjoinrequest) and [Telegram throttling](https://core.telegram.org/bots/faq#broadcasting-to-users).
