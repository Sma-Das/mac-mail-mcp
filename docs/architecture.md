# Architecture

Most mail reads don't need Mail.app: bodies are on disk as `.emlx` files and
metadata is in Mail's own SQLite database, the Envelope Index. Each tool takes
the fastest path that can answer it:

| Layer | Latency | Used by |
|-------|---------|---------|
| `.emlx` read | 1-5 ms | `get_email()`, `get_emails_batch()`, links, attachments |
| Envelope Index SQL | 1-5 ms | `get_emails()`, `triage_inbox()`, live read/flagged state |
| FTS5 index | 1-20 ms | `search()`, `get_thread()` |
| JXA (Apple Events) | 100-300 ms | `list_mailboxes()`, account names, and the fallback for the rest |

## The `.emlx` format

Undocumented by Apple; three sections:

```
1255                          ← byte count of the MIME section
From: sender@example.com      ← RFC 5322 message
...
<?xml version="1.0"?>         ← plist: Mail's metadata
```

- Plist `flags` is a bitmask: bit 0 read, 1 deleted, 2 answered, 4 flagged,
  6 draft.
- `.partial.emlx` holds the MIME skeleton only; attachment payloads sit at
  `Attachments/<message id>/<part number>/<filename>`.
- Layout: `~/Library/Mail/V10/<account UUID>/<mailbox>.mbox/<store>/Data/<shards>/Messages/<id>.emlx`.
  Shards are the digits of `id // 1000` reversed: 123456 is in `3/2/1`.
  Nested mailboxes are nested `.mbox` folders. Ids are unique per mailbox only.

## JXA

Every property access is one Apple Event round trip (3-10 ms), so reading `P`
properties of `N` messages one by one costs `N × P` trips. Asking the
*collection* for a property returns the whole column in one:
`MailCore.batchFetch()` needs `P` trips, about 87x faster at 50 messages.

## The search index

`~/.apple-mail-mcp/index.db`: SQLite, WAL, with an FTS5 table in
external-content mode over `emails` (no second copy of the text, kept in step
by triggers), Porter stemming and BM25 ranking.
[`index/schema.py`](../src/apple_mail_mcp/index/schema.py) is the schema's
source of truth.

It is separate from the Envelope Index because that has no message bodies and
no full-text search, and its schema changes between macOS releases.

**Sync** diffs a walk of the store against the index: new files are parsed and
inserted, missing ones deleted, moved ones re-pathed, and changed ones (size or
mtime) re-parsed. Files that fail to parse go to `failed_index_jobs` and are
retried. `--watch` applies file events as they arrive.

**One writer.** Several servers can run at once; a file lock picks the one that
syncs, and the others only read.

## `get_email()` cascade

```
0  .emlx on disk, via the index path         1-5 ms
1  JXA, given or default mailbox             ~100 ms
2  index lookup for the mailbox, then JXA    ~150 ms
3  JXA over every mailbox (15 s, 50 boxes)   500 ms+
```

All four return the same schema.

## Security

| Threat | Mitigation |
|--------|------------|
| Prompt injection through mail | Content is labelled untrusted; text hidden by HTML styling is dropped; links are limited to public http(s) hosts |
| SQL / FTS5 / JXA injection | Bound parameters; query sanitizing; `json.dumps()` for every value in a script |
| Reading files outside the store | Paths must resolve inside the Mail store; no symlinks (`O_NOFOLLOW` plus a check on the opened descriptor) |
| Hostile messages | 25 MB cap; per-message isolation, so one bad file cannot stop indexing |
| Leaking an excluded account | Exclusions fail closed; a hidden account looks like a missing one |
| Local exposure | State directory `0700`, database and attachment cache `0600`, cache size capped |
