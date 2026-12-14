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
grant does not retire 25 good videos. On seeing it, re-run the auth helper and
drop the new `token.json` into the secrets mount.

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

Set these to get a push instead of only a log line:

| Variable | Purpose |
|---|---|
| `NTFY_SERVER_URL` | ntfy base URL (its JSON API wants the server root) |
| `NTFY_TOPIC` | topic with the `#failure-notifications` subscriber |
| `NTFY_ACCESS_TOKEN` | bearer token |

With any of the three unset the job behaves exactly as before: exit 3, loud
stderr, no push. Alerting is an improvement, not a dependency. The notifier
fails open on every path (unconfigured, partially configured, host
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

## Remaining work

- Publish the image so `linkding-companion` can pull it, and set
  `ENABLE_YOUTUBE_WATCHLATER=true` on the host.
- Put `client_secret.json` and `token.json` in the secrets directory, mode 600,
  owned by the user the job runs as.
- Decide whether `watch-later/failed` gets a review step, so given-up items can
  be retried or dismissed deliberately rather than accumulating unseen.
