# AutoBot

AutoBot approves Telegram chat join requests and supports private welcome messages and owner broadcasts. Run one Render web service per bot, with its own MongoDB database. This release uses CPython 3.15.3, Flask, Gunicorn and a MongoDB replica set or sharded cluster with transactions. A standalone mongod cannot provide the required atomic snapshot and checkpoint semantics.

## Configuration

| Environment variable | Value |
| --- | --- |
| `BOT_TOKEN` | Telegram bot token. Keep it in Render secrets. |
| `MONGODB_URI` | Existing Atlas connection string. The database user needs read/write and index creation permissions. |
| `MONGODB_DB` | Existing database name, default `joinbot`. Do not point a test bot at this database. |
| `OWNER`, `OWNER_ID`, `OWNER_IDS`, `OWNER_<number>` | Each accepts one or more positive Telegram user IDs separated by commas. All matching variables are combined at startup. Spaces, blank entries and duplicates are ignored. |
| `RENDER_EXTERNAL_URL` | Public HTTPS origin supplied by Render. |
| `PORT` | Render port, default 10000. |

Move your trusted IDs to the owner variables in Render and restart the service. Legacy admin variables no longer grant access. Numbered variables can have gaps. For example, `OWNER=101,202` and `OWNER_500=202,303` grant access to three owners. Without valid owner IDs, owner commands are disabled and pending broadcasts lose authorization. Public /start remains available.

Render reads `.python-version`. Check for an overriding `PYTHON_VERSION` in the dashboard. Build with `pip install --only-binary=:all: -r requirements.txt && pip check`. Both `python main.py` and `gunicorn -c gunicorn.conf.py bot:app` use one process, four HTTP threads and the same lifecycle hooks. Keep preload disabled. Do not launch a second bot or a separate polling service. Never paste the webhook URL, credentials or message bodies into logs or issues.

## Private commands

| Command | Behavior |
| --- | --- |
| /start | Show the built-in welcome or the current saved message. Available to everybody. |
| /setstart | Wait for the owner's welcome message. |
| /default | Restore the built-in welcome. |
| /joinmessage | Wait for the owner's join message. |
| /empty | Clear only the join message. Approval stays enabled. |
| /broadcast | Copy one owner message to a snapshot of saved users. Sending the next message starts delivery without a confirmation step. |
| /stats | Show user and delivery counts, join activity, database status, uptime and your most recent broadcast summary. |
| /cancel | Cancel the current setup or stop the owner's active broadcast. |

Only configured owners can use the last seven commands. Setup expires after 30 minutes. The original text, photo, video, animation, document, voice, audio, video note and sticker types remain available. Album grouping is outside the original one-message broadcast flow. Saved messages support `{mention}`, `{chat}` and `{bot_mention}`. Keep original message sources accessible. AutoBot preserves them, uses copyMessage where possible and can reconstruct supported saved content from entities and Telegram file IDs if Telegram confirms the source is missing.

## Prompts and navigation

The eight commands use private prompts. AutoBot has no internal inline menu, parent pages or destination picker. Broadcasts target a snapshot of saved users. Owner-provided buttons, captions and formatting pass through unchanged. Bot-authored prompts use italic English text with an uppercase, bold, underlined heading and a blank line. A sparkle marks success.

A successful fresh response queues the command and previous bot reply for deletion together. Telegram may restrict deletion. Owner-supplied source messages stay intact. Opening /stats or /start exits an unfinished setup. Already running deliveries continue unless cancelled. A broadcast edits its status into a report while that page is open. If you move on, use /stats for the last completed summary. This summary shares the existing seven-day flow expiry, refreshed by activity.

## Behavior during failures

A successful webhook response follows a majority-acknowledged write for supported updates. A database outage returns HTTP 503. MongoDB holds the durable queue. A dispatcher lease and individual claims protect against concurrent workers. There are separate threads for approvals, owners, users, broadcasts and maintenance. A shared cooldown blocks API calls across these workers. A cancellation can be recorded while the Telegram confirmation must wait.

For known private users the configured join message follows confirmed approval. A new requester may only be reachable for five minutes **before** the request is processed. AutoBot tries the temporary contact ID first in that case. A message can therefore arrive before an approval that later fails. Avoid promises of completed membership in that template. Grant the bot permission to invite users in each intended chat.

Broadcast membership is captured in 256-ID pages in a snapshot transaction. A task edits its initial status message for the final report. An interrupted send with uncertain delivery is recorded for investigation and excluded from delivered and failed counts. Telegram has no universal send idempotency key. Never replay unknown sends automatically. Keep sources available. New broadcasts can fall back to saved text or Telegram file IDs for supported media after a confirmed missing source. Literal broadcast text is never expanded as a template. Older queued broadcasts and copy-only types still require the original source.

The original `users`, `settings` and `stats` collections and `user_id_retention_365d` TTL stay in place. Ordinary activity does not extend the one-year lifetime. Only confirmed blocked/deactivated broadcast recipients are removed early. New `jobs`, `flows`, `pages` and `runtime` collections are additive. Completed update receipts and UI references normally expire after seven days. Active work and unresolved records have no automatic expiry. Review unresolved records privately. Restrict access to the database and backups.

## Checks and rollout

Use a full Git clone so the characterization tests can read the pinned original commit. Install the locked wheels and place a local mongod binary on PATH or set `MONGOD_BIN`. From the project root, run the following commands separately. The harness starts an isolated single-member replica set on loopback port 27081, uses temporary databases and a fake Telegram transport, then shuts down.

```sh
python -m compileall -q .
python -m tests.local
python -m tests.local python -m tests.benchmark --original
python -m tests.local python -m tests.benchmark
```

The test harness requires an unused local port. The volume simulation uses virtual recipients. The benchmark uses real MongoDB and synthetic three-millisecond Telegram responses. The benchmark reports encoded Telegram request bodies and MongoDB command and reply sizes. These exclude protocol overhead, compression and TLS. See [the earlier implementation report](IMPLEMENTATION.md) for the original migration, deployment caveats and rollback.

`GET /health` and `GET /` expose only readiness. HTTP 200 checks local initialization, worker liveness and a current database ping. Check Telegram webhook registration and actual traffic separately. Render Free can sleep. Work resumes when the process wakes and election succeeds. No artificial keep-alive is used.
