# linkding-to-youtube

Pushes Linkding `watch-later` bookmarks into a YouTube playlist.

One pass per run, then exit. Intended to run as a job in
[`linkding-companion`](https://github.com/lmorchard/linkding-companion)
alongside the other `*-linkding-sync` tools.

## Why a playlist and not Watch Later

YouTube Data API v3 **cannot** write to the special `WL` playlist. Verified
against the live API rather than assumed:

```
POST /youtube/v3/playlistItems  {"snippet":{"playlistId":"WL",...}}
-> HTTP 400  reason=playlistOperationUnsupported
   "The API does not support the ability to insert videos into the
    specified playlist."
```

So this targets an ordinary playlist the account owns. It appears in the same
Library shelf on TV, Android and iOS clients. Nobody has to keep a browser
awake, and there is no UI automation to drift.

## The queue is the `unread` flag

Decided in [lmorchard-homelab#159](https://github.com/lmorchard/lmorchard-homelab/issues/159).

- A bookmark is **queued** while it is tagged `watch-later` and `unread`.
- A confirmed enqueue **clears `unread`**. Queueing was the action; YouTube
  owns it from there.
- A failure **leaves `unread` alone** so the next run retries.
- After **3** attempts the bookmark is tagged `watch-later/failed` and `unread`
  is cleared. `unread` alone cannot express "tried and gave up", and retrying
  forever costs an API call every run and never succeeds.

Two Linkding behaviours this relies on, both verified:

- `unread` is a **server-side filter** (`?unread=yes`), so the queue is one
  query.
- Tag filters **do not nest** — `#watch-later/failed` is a separate tag, not a
  child — so the failed exclusion is done client-side.
- `PATCH tag_names` **replaces** the tag set rather than merging, so every tag
  write here sends the full desired list.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `LINKDING_URL_INTERNAL` / `LINKDING_TOKEN` | — | Linkding API |
| `YT_CLIENT_SECRET` | — | path to the OAuth client JSON |
| `YT_TOKEN` | — | path to the token JSON (needs `refresh_token`) |
| `YT_PLAYLIST_ID` | — | target playlist id |
| `WATCHLATER_TAG` | `watch-later` | source tag |
| `WATCHLATER_RETRY_CEILING` | `3` | attempts before giving up |
| `WATCHLATER_MAX_PER_RUN` | `25` | safety cap per tick |
| `WATCHLATER_STATE_FILE` | `/data/watchlater-state.json` | attempt counters |
| `WATCHLATER_DRY_RUN` | `false` | log actions without writing |
| `WATCHLATER_REAUTH_ALERT_INTERVAL_HOURS` | `24` | minimum hours between dead-grant alerts (`0` = every run) |

## The OAuth caveat, and it matters

The token is a **user** grant with scope `youtube.force-ssl`, not a service
account — playlist items belong to a person, so a service account cannot write
them.

A consumer Google account can only use **External** user type. External +
**Testing** expires refresh tokens after **7 days**; External + **Published**
requires Google verification for a sensitive scope. Without a Workspace domain
(Internal user type, which never expires), the grant must be refreshed
periodically.

So expect this roughly weekly:

```
FATAL: refresh token rejected (invalid_grant)…
exit 3
```

The run exits **3** rather than marking the queue failed, precisely so a dead
grant does not retire 25 good videos. On seeing it, re-run `auth.py` (see
Re-auth procedure) and replace the new `token.json` in the secrets mount.

## Alerting on the re-auth chore

A dead grant exits **3** and, if ntfy is configured, pushes an alert. Both
behaviours verified against a deliberately invalid refresh token:

```
FATAL: refresh token rejected (invalid_grant). The OAuth client is likely
       still in Testing mode; re-run auth and publish the app.
notify: alert not sent          # ntfy unconfigured in that test
exit code: 3
```

The queue was byte-for-byte unchanged afterwards (15 queued, 0 tagged failed).
The run stops after reading the queue and before writing anything, so a dead
token cannot retire good videos.

**The alert is throttled to once per 24 hours per outage streak.** A dead grant
fails every hourly tick, so an un-throttled alert is 24 identical pushes a day
until somebody re-auths — which trains you to ignore the one alert that matters.
The throttle record lives in the job's state file, so it survives the throwaway
container, and a successful run clears it so the *next* breakage alerts
immediately rather than waiting out a stale window.

The exit code is unaffected: it stays **3** on every failing run, throttled or
not. Only the message is rate-limited, so the orchestrator's failure accounting
and any exit-code monitoring still see every attempt. Suppressed ticks log:

```
notify: re-auth alert suppressed (already sent within 24h)
```

Set `WATCHLATER_REAUTH_ALERT_INTERVAL_HOURS=0` to alert every run.

There is a second alert for the other silent failure: **videos given up on**.
`watch-later/failed` is otherwise invisible — the unread flag is cleared, so
nothing in the queue surfaces it and no other step reads that tag. When any
video retires in a run, one ntfy message lists them (up to 10, then a count).
A healthy run stays silent:

```
SKIP (not a video URL, tagging watch-later/failed): https://example.com/x
notify: retired alert not sent        # ntfy unconfigured; still exits 0
```

Note that withdrawal is non-fatal: the run did its real work, so a failed
notification must not turn it into a failure.

Set these to get pushes:

| Variable | Purpose |
|---|---|
| `NTFY_SERVER_URL` | ntfy base URL (its JSON API wants the server root) |
| `NTFY_TOPIC` | topic with the `#failure-notifications` subscriber |
| `NTFY_ACCESS_TOKEN` | bearer token |

With any of the three unset the job behaves exactly as before: exit 3 on a dead
grant, loud stderr, no push. Alerting is an improvement, not a dependency. The
notifier fails open on every path (unconfigured, partially configured, host
unreachable), so it can never turn one failure into two.

Priority is **4** (high), not 5 (urgent): a stalled convenience queue should
buzz a phone, not override Do Not Disturb at 03:00.

**Why ntfy and not Grafana:** the orchestrator's `run_step` already records
pipeline failures, so a Grafana alert would need a new metric exporter for a
single-reason signal. ntfy is already the channel for this exact class of
event — `decafclaw-notify-failure@.service` publishes there on failed units —
so reusing it keeps one path for "something broke, tell Les".

## Tests

```
python3 -m unittest test_sync -v
```

Covers URL extraction (all the YouTube URL shapes, trailing-parameter
stripping, non-video rejection) and state-file resilience. Deliberately
network-free: the API behaviour was verified by hand, and a test needing a live
token would rot.

## Unattended operation

The job is designed to run hourly with nobody watching. What that requires and
what breaks in practice:

**Credential placement.** Both files go in the secrets directory, mode 600:

```
secrets/youtube/client_secret.json
secrets/youtube/token.json
```

`token.json` must contain a `refresh_token`; the access token is refreshed in
memory each run and never written back. The mount is read-only (`:ro`) for that
reason — a compromised job cannot rewrite its own credential.

**What needs a human, and how you find out.** Two things only:

| Situation | Signal |
|---|---|
| OAuth grant expired (weekly, while the client is in Testing) | exit 3 + ntfy "re-auth needed" |
| Videos retired to `watch-later/failed` | ntfy "N video(s) given up on" |

Everything else is self-healing: transient API errors retry against the 3-attempt
ceiling, a video already in the playlist clears its flag rather than
double-inserting, and a corrupt state file is rebuilt rather than blocking the
queue.

**Re-auth procedure.** Roughly weekly until the OAuth client can be moved to an
Internal (Workspace) user type, which is the only configuration where consumer
refresh tokens do not expire:

1. Run the auth helper (`auth.py`) against `client_secret.json`:

   ```
   python3 auth.py --client-secret secrets/youtube/client_secret.json \
                   --out secrets/youtube/token.json
   ```

   It prints a consent URL and waits for the code. No browser is needed on the
   host itself — open the URL anywhere.
2. Complete consent in a signed-in browser; the redirect to `localhost` will
   fail, which is expected. Paste the failed URL (or just the `code=` value)
   back at the prompt.
3. The helper writes `token.json` at mode 600 itself. Nothing to chmod by hand.
4. Next hourly tick resumes. Nothing in Linkding needs touching — the queue was
   never modified while the grant was dead.

**Why not a longer-lived grant.** Playlist items belong to a person, so this
needs a user OAuth grant rather than a service account, and a service-account
key (which does not expire) cannot write to a user's playlist. A consumer Google
account can only use External user type: Testing expires refresh tokens after 7
days, and Published requires Google verification for the sensitive
`youtube.force-ssl` scope.

## Remaining work

- Decide whether retired videos deserve an occasional sweep beyond the ntfy
  alert — the tag is discoverable but nothing lists it on a schedule.
- Publishing the OAuth client is **not** a path: it needs Google verification
  for the sensitive `youtube.force-ssl` scope, which this project will not go
  through. So the weekly re-auth is permanent, and the throttle above is the
  mitigation. An Internal user type would fix it, but that needs a Workspace
  domain this account does not have.

## Deployed

Live on `myriad-docker` as a `linkding-companion` job. First real run drained
the whole queue:

```
queued: 15 bookmark(s) tagged #watch-later and unread
ALREADY IN PLAYLIST 7OmmY-Xy1J8: clearing queue flag     (x5)
ADDED Vs3sHKurgzg ... x2qbWFKDAH4                        (x10)
--- added=10 already_present=5 failed=0 skipped=0 ---
```

Afterwards: `unread=0`, `failed=0`.

Two bugs were found only by running it for real, and both are worth knowing
about because the tests and CI were green throughout:

**The image was missing `notify.py`.** The Dockerfile `COPY` predated it, so the
container raised `ModuleNotFoundError` on import. CI passes because its test job
runs against the checkout, not the image. Smoke-test the built image:

```
docker run --rm --entrypoint sh <image> -c 'cd /app && python3 -c "import linkding,notify,sync,youtube_api"'
```

**A stale access token was trusted from disk.** `token()` read `access_token`
from the mounted token.json, but the mount is read-only, so a refreshed token
can never be written back — the same stale value was reused every run, and one
hour after auth every call 401'd. Worse, 401 fell through the generic error path
and consumed a per-video retry slot, so fifteen items each logged
`attempt 1/3, will retry` while `added=0 ... failed=0` looked like a quiet run.
`token()` now always refreshes, and 401 raises `AuthError`, which aborts the run
rather than counting an attempt.

The general lesson: a green CI build says nothing about whether the container
works. Run the job once against real services before believing it.

## Alerting is wired and verified

The stack `.env` on the host carries:

```
NTFY_SERVER_URL=https://ntfy.lmorchard.com
NTFY_TOPIC=lmorchard-decafclaw
NTFY_ACCESS_TOKEN=<dedicated token, label linkding-to-youtube>
```

A **dedicated token** rather than the agent's, so revoking this job cannot break
the agent's notifications, and vice versa. Minted on synobian:

```
docker exec <ntfy> ntfy token add --label linkding-to-youtube lmorchard
```

The ACL that makes it work: the `lmorchard` ntfy user has read+write on
`lmorchard-%`, which covers `lmorchard-decafclaw`. The topic requires auth
(`NTFY_AUTH_DEFAULT_ACCESS=deny-all`), so an unauthenticated publish is refused
with 403 — verified, not assumed.

End-to-end delivery checked from *inside the published image*, not just locally:

```
docker run --rm -e NTFY_SERVER_URL=… -e NTFY_TOPIC=… -e NTFY_ACCESS_TOKEN=… \
  --entrypoint python3 ghcr.io/lmorchard/linkding-to-youtube:latest \
  -c "import notify; print('alert sent:', notify.notify_reauth_needed('probe'))"
-> alert sent: True

  notify_videos_retired(['dQw4w9WgXcQ','aaaaaaaaaaa'])  -> True
  notify_videos_retired([])                             -> True (quiet)
```

The orchestrator does **not** need these variables. It shells out to
`docker compose run`, and compose resolves the job service's `environment:`
block from `.env` itself. Confirmed by inspecting the running job container:

```
TOPIC=lmorchard-decafclaw
SERVER=https://ntfy.lmorchard.com
TOKEN_SET=yes
```

One consequence worth knowing: with an empty queue the job exits before touching
credentials at all, so an empty queue produces no API calls and no alerts.
