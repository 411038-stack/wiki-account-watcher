# Wiki Account Watcher 2.0

- Detection: 10 or more new-account log entries within a rolling 10-minute window.
- Schedule: GitHub Actions every 15 minutes (best effort; may be delayed).
- Retention: event history kept for 40 minutes to inspect rolling 10-minute windows between runs.
- Subscribers: read from `Wikipedia:Wiki Account Watcher/訂閱名單`.
- Delivery: individual user-talk-page notices are prepared in dry-run mode.
- Publishing: disabled until the task has the required Chinese Wikipedia bot approval.

## Subscription page format

Create the page on Chinese Wikipedia and add one entry per line:

```wikitext
* [[User:ExampleA]] — alerts=all
* [[User:ExampleB]] — alerts=high
```

The parser defaults to `all` when no setting is supplied. `high` is reserved for a
future severity tier; the current initial implementation has one threshold alert.

## GitHub installation

1. Upload `main.py`, `requirements.txt`, and `.github/workflows/monitor.yml`.
2. Keep the repository private during development if possible.
3. Actions needs `contents: write` to commit `data/state.json`.
4. The first manual run initializes the log ID baseline and sends no alert.
5. Review workflow logs for `[DRY-RUN]` recipient lines.

Optional repository Actions secrets:
- `WIKI_USER_AGENT`: descriptive User-Agent with a contact method.
- `WIKI_BOT_USERNAME`: Bot Password login username.
- `WIKI_BOT_PASSWORD`: Bot Password secret.

Do not put credentials in source files or commit them. The workflow hard-codes
`WIKI_POST_ENABLED=0` and `WIKI_BOT_APPROVED=0`. Do not change those values until
the bot task has been approved and its permitted scope is clear.

## Important timing limitation

The workflow is scheduled every 15 minutes, while the detection window is 10 minutes.
The program scans the interval since the previous run and checks rolling windows, so
it can identify a burst that occurred between runs. However, notification arrives
at the next successful run and may be delayed. GitHub scheduled workflows are
best-effort, not real-time, and are not guaranteed to start exactly on schedule.

## Caution

The alert indicates only a rise in account-creation volume. It does not establish
sockpuppetry, identity, abuse, or a policy violation. Respect bot-exclusion templates
and community policy. Subscription is opt-in, not permission to bypass exclusions.
