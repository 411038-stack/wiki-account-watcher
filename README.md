# Wiki Account Watcher 2.1

- Detection: 10 or more new-account log events in a rolling 10-minute window.
- Schedule: GitHub Actions every 15 minutes (best effort; not real-time).
- Subscription page: `User:Foxy.bot/訂閱`.
- Per-recipient states: pending, failed, posted, already_present, skipped_opt_out.
- Dry-run previews do not count as successful delivery.
- Failed recipients remain retryable on subsequent runs.
- A stable marker is checked before appending a notice to reduce duplicate posts after ambiguous network failures.
- State migration preserves 2.0 `sent_alerts` as legacy audit data, not delivery receipts.
- API pagination has a safety cap; the checkpoint is not advanced if the cap is reached.

## Subscription format

One opted-in user per line:

```wikitext
* [[User:ExampleA]] — alerts=all
* [[User:ExampleB]] — alerts=high
```

`high` currently behaves like `all`; a separate severity tier is not implemented. Users subscribe/unsubscribe by adding/removing their own line on the subscription page.

## Safety

The included workflow hard-codes `WIKI_POST_ENABLED: "0"` and `WIKI_BOT_APPROVED: "0"`. Do not enable publishing until the task has the required Chinese Wikipedia bot approval and its scope is settled. Never put passwords or tokens in source files or chat.

## Upgrade

Replace `main.py`, `.github/workflows/monitor.yml`, and `README.md` with this package. Keep the existing `data/state.json`; the program migrates it automatically. Commit the changes, run Actions manually, and inspect the dry-run logs. Keep the repository private during development if possible.

## Timing and interpretation

GitHub scheduled workflows are best-effort and may be delayed. A 15-minute schedule is not real-time. An account-creation burst is only an activity-volume signal; it does not establish sockpuppetry, common identity, abuse, or a policy violation.
