"""Hermetic performance benchmark on a generated mail store.

Never touches Mail.app or ``~/Library/Mail``. It writes a
deterministic fake store (``.emlx`` files plus an Envelope Index) and
times the package's own hot paths, so two revisions can be compared on
identical work::

    # generate once
    uv run python -m benchmarks.synthetic generate /tmp/store --emails 20000

    # time the current checkout, then another revision's src/
    uv run python -m benchmarks.synthetic run /tmp/store --json new.json
    git worktree add /tmp/base main
    PYTHONPATH=/tmp/base/src uv run python -m benchmarks.synthetic \
        run /tmp/store --json base.json

    uv run python -m benchmarks.synthetic compare base.json new.json

Each scenario also records a result fingerprint. ``compare`` flags a
scenario whose fingerprint changed, so a "speedup" that returns
different data is visible.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import functools
import hashlib
import inspect
import json
import os
import random
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

SEED = 7
NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
ACCOUNTS = {
    "AAAAAAAA-0000-4000-8000-000000000001": "Work",
    "BBBBBBBB-0000-4000-8000-000000000002": "Personal",
    "CCCCCCCC-0000-4000-8000-000000000003": "Side",
}
MAILBOXES = (
    ("INBOX", 0.45),
    ("Archive", 0.30),
    ("Sent Messages", 0.10),
    ("[Gmail]/All Mail", 0.10),
    ("Inbox/Clients", 0.05),
)

_COMMON = (
    "the meeting report invoice project update please review budget "
    "quarterly deadline schedule team client contract payment order "
    "shipping account password security notice weekly summary customer "
    "design release feature issue ticket support question answer thanks "
    "regards tomorrow today morning travel flight hotel booking receipt"
).split()


def _vocabulary(rng: random.Random, size: int = 20_000) -> list[str]:
    syll = [c + v for c in "bcdfghjklmnprstvz" for v in "aeiou"]
    return [
        "".join(rng.choice(syll) for _ in range(rng.randint(2, 4)))
        for _ in range(size)
    ]


class _Text:
    """Zipf-ish text: a few very common words over a long tail."""

    def __init__(self, rng: random.Random):
        self.rng = rng
        self.vocab = _vocabulary(rng)

    def words(self, n: int) -> str:
        r = self.rng
        return " ".join(
            r.choice(_COMMON)
            if r.random() < 0.45
            else self.vocab[int(len(self.vocab) * r.random() ** 3)]
            for _ in range(n)
        )

    def html(self, paragraphs: int) -> str:
        rows = []
        for i in range(paragraphs):
            rows.append(
                f'<tr><td style="padding:12px;font-size:14px;color:#333">'
                f"<p>{self.words(35)}</p>"
                f'<a href="https://example.com/p/{i}?u={i * 7919}" '
                f'style="color:#06c;text-decoration:none">'
                f"{self.words(3)}</a></td></tr>"
            )
        css = "".join(
            f".c{i}{{margin:0;padding:{i}px;color:#{i:06x}}}"
            for i in range(120)
        )
        return (
            f"<html><head><title>x</title><style>{css}</style></head><body>"
            f'<div style="display:none">{self.words(12)}</div>'
            f"<table>{''.join(rows)}</table></body></html>"
        )


def _emlx(mime: str, read: bool, flagged: bool) -> bytes:
    raw = mime.encode()
    flags = (1 if read else 0) | (16 if flagged else 0)
    plist = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        f'<plist version="1.0"><dict><key>flags</key><integer>{flags}'
        "</integer></dict></plist>\n"
    )
    return f"{len(raw)}\n".encode() + raw + plist.encode()


def generate(store: Path, count: int) -> None:
    """Write ``store/V10`` with ``count`` messages and an Envelope Index."""
    rng = random.Random(SEED)
    text = _Text(rng)
    root = store / "V10"
    if root.exists():
        raise SystemExit(f"{root} already exists; remove it first")
    (root / "MailData").mkdir(parents=True)

    env = sqlite3.connect(root / "MailData" / "Envelope Index")
    env.executescript("""
        CREATE TABLE mailboxes (ROWID INTEGER PRIMARY KEY, url TEXT);
        CREATE TABLE subjects (ROWID INTEGER PRIMARY KEY, subject TEXT);
        CREATE TABLE addresses (
            ROWID INTEGER PRIMARY KEY, address TEXT, comment TEXT);
        CREATE TABLE messages (
            ROWID INTEGER PRIMARY KEY, message_id INTEGER, sender INTEGER,
            subject INTEGER, mailbox INTEGER, date_received INTEGER,
            read INTEGER, flagged INTEGER, deleted INTEGER DEFAULT 0,
            conversation_id INTEGER, automated_conversation INTEGER);
        CREATE TABLE labels (
            message_id INTEGER, mailbox_id INTEGER,
            PRIMARY KEY (message_id, mailbox_id)) WITHOUT ROWID;
        CREATE INDEX messages_mailbox_date_index
            ON messages(mailbox, date_received);
        CREATE INDEX messages_date_index ON messages(date_received);
        CREATE INDEX messages_sender_index ON messages(sender);
        CREATE INDEX messages_conversation_index ON messages(conversation_id);
    """)

    boxes: dict[tuple[str, str], int] = {}
    for uuid in ACCOUNTS:
        for name, _ in MAILBOXES:
            boxes[(uuid, name)] = len(boxes) + 1
            url = name.replace("[", "%5B").replace("]", "%5D")
            env.execute(
                "INSERT INTO mailboxes VALUES (?, ?)",
                (len(boxes), f"imap://{uuid}/{url.replace(' ', '%20')}"),
            )
    people = [f"person{i}@example.com" for i in range(400)]
    lists = [f"newsletter{i}@example.net" for i in range(80)]
    mine = {u: f"me@{n.lower()}.example" for u, n in ACCOUNTS.items()}
    addr_id: dict[str, int] = {}
    for a in (*people, *lists, *mine.values()):
        addr_id[a] = len(addr_id) + 1
        env.execute(
            "INSERT INTO addresses VALUES (?, ?, ?)",
            (addr_id[a], a, a.split("@")[0].title()),
        )

    blob = base64.b64encode(rng.randbytes(150_000)).decode()
    blob = "\n".join(blob[i : i + 76] for i in range(0, len(blob), 76))
    uuids = list(ACCOUNTS)
    names = [m for m, _ in MAILBOXES]
    weights = [w for _, w in MAILBOXES]
    threads: list[str] = []

    for mid in range(1, count + 1):
        account = rng.choices(uuids, (0.5, 0.35, 0.15))[0]
        mailbox = rng.choices(names, weights)[0]
        sent = NOW - timedelta(minutes=(count - mid) * 25)
        from_me = mailbox == "Sent Messages"
        bulk = not from_me and rng.random() < 0.55
        sender = (
            mine[account] if from_me else rng.choice(lists if bulk else people)
        )
        subject = text.words(rng.randint(3, 8)).capitalize()
        header_id = f"<m{mid}@mail.example>"
        reply_to = ""
        conv = mid
        if threads and not bulk and rng.random() < 0.5:
            root_id = rng.choice(threads[-300:])
            conv = int(root_id[2:].split("@")[0])
            reply_to = f"In-Reply-To: {root_id}\nReferences: {root_id}\n"
            subject = "Re: " + subject
        elif not bulk:
            threads.append(header_id)
        to = rng.choice(people) if from_me else mine[account]
        received = "".join(
            f"Received: from mx{i}.example.com by mx{i + 1}.example.com;\n"
            f" {format_datetime(sent)}\n"
            for i in range(4)
        )
        head = (
            f"{received}From: {sender.split('@')[0].title()} <{sender}>\n"
            f"To: Me <{to}>\nCc: {rng.choice(people)}, {rng.choice(people)}\n"
            f"Subject: {subject}\nDate: {format_datetime(sent)}\n"
            f"Message-ID: {header_id}\n{reply_to}"
            f"DKIM-Signature: v=1; a=rsa-sha256; b={'k' * 340}\n"
            + ("List-Id: <l.example.net>\n" if bulk else "")
            + "MIME-Version: 1.0\n"
        )
        if bulk:
            html = text.html(rng.randint(15, 70))
            if rng.random() < 0.6:
                mime = (
                    f"{head}Content-Type: text/html; charset=utf-8\n\n{html}\n"
                )
            else:
                mime = (
                    f'{head}Content-Type: multipart/alternative; boundary="b"'
                    "\n\n--b\nContent-Type: text/plain; charset=utf-8\n\n"
                    f"{text.words(400)}\n--b\n"
                    f"Content-Type: text/html; charset=utf-8\n\n{html}\n--b--\n"
                )
        elif rng.random() < 0.12:
            mime = (
                f'{head}Content-Type: multipart/mixed; boundary="b"\n\n--b\n'
                "Content-Type: text/plain; charset=utf-8\n\n"
                f"{text.words(120)}\n--b\n"
                "Content-Type: application/pdf\n"
                "Content-Transfer-Encoding: base64\nContent-Disposition: "
                f'attachment; filename="report-{mid % 97}.pdf"\n\n{blob}\n'
                "--b--\n"
            )
        else:
            mime = (
                f"{head}Content-Type: text/plain; charset=utf-8\n\n"
                f"{text.words(rng.randint(30, 500))}\n"
            )
        read, flagged = rng.random() < 0.85, rng.random() < 0.02
        box_dir = root / account
        for part in mailbox.split("/"):
            box_dir = box_dir / f"{part}.mbox"
        shard = [*reversed(str(mid // 1000))] if mid >= 1000 else []
        folder = box_dir.joinpath(account, "Data", *shard, "Messages")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{mid}.emlx"
        path.write_bytes(_emlx(mime, read, flagged))
        stamp = sent.timestamp()
        os.utime(path, (stamp, stamp))

        env.execute("INSERT INTO subjects VALUES (?, ?)", (mid, subject))
        env.execute(
            "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                mid,
                mid * 104729,
                addr_id[sender],
                mid,
                boxes[(account, mailbox)],
                int(stamp),
                int(read),
                int(flagged),
                conv,
                int(bulk),
            ),
        )
        if mailbox == "[Gmail]/All Mail" and rng.random() < 0.5:
            env.execute(
                "INSERT INTO labels VALUES (?, ?)",
                (mid, boxes[(account, "INBOX")]),
            )
    env.commit()
    env.execute("ANALYZE")
    env.commit()
    env.close()
    print(f"wrote {count} messages under {root}")


# --------------------------------------------------------------- scenarios


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()[:12]


class Bench:
    def __init__(self, samples: int):
        self.samples = samples
        self.results: dict[str, dict] = {}

    def time(self, name, fn, *, samples=None, setup=None, digest=None):
        times: list[float] = []
        out = None
        for _ in range(samples or self.samples):
            if setup:
                setup()
            start = time.perf_counter()
            out = fn()
            times.append((time.perf_counter() - start) * 1000)
        self.results[name] = {
            "median_ms": statistics.median(times),
            "min_ms": min(times),
            "max_ms": max(times),
            "samples": len(times),
            "digest": _digest(digest(out) if digest else out),
        }
        r = self.results[name]
        print(
            f"{name:34s} {r['median_ms']:10.2f} ms  "
            f"[{r['min_ms']:.2f} - {r['max_ms']:.2f}] n={r['samples']}",
            file=sys.stderr,
        )
        return out


def _index_digest(db: Path) -> str:
    """Hash of every indexed value, attachments and a few FTS queries."""
    conn = sqlite3.connect(db)
    h = hashlib.sha256()
    for sql in (
        "SELECT account, mailbox, message_id, subject, sender, content, "
        "date_received, emlx_path, attachment_count, date_epoch, sender_name, "
        "sender_address, recipients, message_id_header, in_reply_to, "
        "thread_key, is_bulk, file_size, file_mtime FROM emails "
        "ORDER BY account, mailbox, message_id",
        "SELECT e.account, e.mailbox, e.message_id, a.filename, a.mime_type, "
        "a.file_size, a.content_id FROM attachments a JOIN emails e "
        "ON e.rowid = a.email_rowid ORDER BY 1, 2, 3, 4",
        "SELECT account, mailbox, message_count FROM sync_state ORDER BY 1, 2",
        "SELECT COUNT(*) FROM emails_fts WHERE emails_fts MATCH 'invoice'",
        "SELECT COUNT(*) FROM emails_fts WHERE emails_fts MATCH "
        "'subject:meeting budget'",
    ):
        for row in conn.execute(sql):
            h.update(repr(tuple(row)).encode())
    # Raises if the FTS index disagrees with the emails table.
    conn.execute(
        "INSERT INTO emails_fts(emails_fts, rank) VALUES('integrity-check', 1)"
    )
    conn.close()
    return h.hexdigest()[:12]


def run(
    store: Path, samples: int, only: str | None, index: Path | None = None
) -> dict:
    """Time the scenarios with a throwaway HOME.

    ``index`` keeps the built index in that directory and reuses it next
    time (one directory per revision), so short alternating runs of two
    revisions are practical on a busy machine.
    """
    work = Path(tempfile.mkdtemp(prefix="amm-bench-"))
    os.environ["HOME"] = str(work)
    for key in [k for k in os.environ if k.startswith("APPLE_MAIL_")]:
        del os.environ[key]
    os.environ["APPLE_MAIL_MAIL_DIR"] = str(store / "V10")
    db = (index.resolve() if index else work / "index") / "index.db"
    os.environ["APPLE_MAIL_INDEX_PATH"] = str(db)
    try:
        return _run(store, db, samples, only)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _run(store: Path, db: Path, samples: int, only: str | None) -> dict:
    import apple_mail_mcp
    from apple_mail_mcp import server, triage
    from apple_mail_mcp.index import IndexManager
    from apple_mail_mcp.index.accounts import AccountMap

    print(f"package: {Path(apple_mail_mcp.__file__).parent}", file=sys.stderr)
    b = Bench(samples)
    AccountMap.get_instance().load_from_jxa(
        [{"id": u, "name": n} for u, n in ACCOUNTS.items()]
    )
    manager = IndexManager.get_instance()

    def want(group: str) -> bool:
        return only is None or group in only.split(",")

    def drop() -> None:
        manager.close()
        for f in db.parent.glob("index.db*"):
            f.unlink()

    # Revisions without parallel parsing just build serially.
    build = manager.build_from_disk
    if "workers" in inspect.signature(build).parameters:
        from apple_mail_mcp.index.bulk_parse import default_workers

        build = functools.partial(build, workers=default_workers())

    def built(n: int) -> tuple:
        return n, _index_digest(db)

    if want("build"):
        b.time(
            "build",
            build,
            samples=3,
            setup=lambda: drop() if db.exists() else None,
            digest=built,
        )
        b.time(
            "build_one_process",
            manager.build_from_disk,
            samples=3,
            setup=drop,
            digest=built,
        )
        b.time("rebuild_in_place", build, samples=3, digest=built)
        os.environ["APPLE_MAIL_INDEX_MAX_EMAILS"] = "500"
        b.time("build_capped_500", build, samples=2, digest=built)
        del os.environ["APPLE_MAIL_INDEX_MAX_EMAILS"]
        build()
    elif not db.exists():
        build()

    if want("sync"):
        b.time("sync_noop", manager.sync_updates)
        # 1000 files rewritten in place with new flags (what reading
        # mail does): fingerprint differs, text identical.
        paths = sorted((store / "V10").rglob("*.emlx"))[:1000]
        original = {p: p.stat().st_mtime for p in paths}
        bump = [0]

        def touch() -> None:
            bump[0] += 1
            for p, m in original.items():
                os.utime(p, (m + bump[0], m + bump[0]))

        try:
            b.time("sync_1000_reflagged", manager.sync_updates, setup=touch)
        finally:
            for p, m in original.items():
                os.utime(p, (m, m))
        manager.sync_updates()

        def forget() -> None:
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("DELETE FROM emails WHERE message_id <= 1000")
            conn.commit()
            conn.close()

        b.time(
            "sync_1000_new",
            manager.sync_updates,
            setup=forget,
            digest=lambda n: (n, _index_digest(db)),
        )

    if want("search"):
        cases = {
            "search_rare": dict(query="babo"),
            "search_common": dict(query="invoice"),
            "search_two_common": dict(query="meeting budget"),
            "search_subject": dict(query="invoice", scope="subject"),
            "search_account": dict(query="invoice", account="Side"),
            "search_mailbox": dict(query="invoice", mailbox="INBOX"),
            "search_dates": dict(
                query="invoice", after="2026-10-01", before="2026-10-20"
            ),
            "search_highlight": dict(query="invoice", highlight=True),
            "search_page_10": dict(query="invoice", offset=200),
            "search_attachment": dict(query="report-1", scope="attachments"),
            "search_none": dict(query="zzzzqqq"),
        }
        for name, kwargs in cases.items():
            b.time(
                name,
                lambda kw=kwargs: asyncio.run(server.search(**kw)),
                samples=b.samples * 3,
            )

    if want("tools"):
        n = manager.get_stats().email_count
        ids = [n - i * 37 for i in range(25)]
        fixed = NOW.timestamp()
        real_time = time.time

        def stable(result: dict) -> list:
            return result["messages"]

        triage.time.time = lambda: fixed
        try:
            b.time(
                "triage_inbox",
                lambda: asyncio.run(triage.triage_inbox()),
                samples=b.samples * 3,
                digest=stable,
            )
            b.time(
                "triage_no_bulk",
                lambda: asyncio.run(
                    triage.triage_inbox(include_bulk=False, limit=100)
                ),
                samples=b.samples * 3,
                digest=stable,
            )
        finally:
            triage.time.time = real_time
        b.time(
            "get_thread",
            lambda: asyncio.run(triage.get_thread(ids[1])),
            samples=b.samples * 3,
        )
        b.time(
            "get_emails_batch_25",
            lambda: asyncio.run(triage.get_emails_batch(ids)),
            samples=b.samples * 3,
        )
        b.time(
            "get_email",
            lambda: asyncio.run(server.get_email(ids[2])),
            samples=b.samples * 3,
        )
        b.time(
            "get_emails_unread",
            lambda: asyncio.run(
                server.get_emails("Work", "INBOX", filter="unread")
            ),
            samples=b.samples * 3,
        )

        def cold_status():
            manager.invalidate_disk_count_cache()
            out = json.loads(asyncio.run(server.index_status()))
            return {
                k: v
                for k, v in out.items()
                if k.endswith("_count") or k == "has_index"
            }

        b.time("index_status_cold", cold_status)
        b.time(
            "is_stale",
            lambda: (manager.invalidate_disk_count_cache(), manager.is_stale()),
        )

    if want("startup"):
        import subprocess

        b.time(
            "import_package",
            lambda: (
                subprocess.run(
                    [sys.executable, "-c", "import apple_mail_mcp"], check=True
                ).returncode
            ),
        )
        b.time(
            "import_and_build_server",
            lambda: (
                subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "from apple_mail_mcp import mcp; mcp.server",
                    ],
                    check=True,
                ).returncode
            ),
        )

    manager.close()
    return b.results


def _load(files: str) -> dict:
    """Merge comma-separated result files: median over their medians."""
    runs = [json.loads(Path(f).read_text()) for f in files.split(",")]
    merged = {}
    for name in runs[0]:
        rows = [r[name] for r in runs if name in r]
        merged[name] = {
            "median_ms": statistics.median(r["median_ms"] for r in rows),
            "digest": "|".join(sorted({r["digest"] for r in rows})),
        }
    return merged


def compare(base: str, new: str) -> None:
    a, b = _load(base), _load(new)
    print("| Scenario | Before | After | Change | Same result |")
    print("|---|--:|--:|--:|:-:|")
    for name in a:
        if name not in b:
            continue
        x, y = a[name], b[name]
        same = "yes" if x["digest"] == y["digest"] else "**NO**"
        ratio = x["median_ms"] / y["median_ms"] if y["median_ms"] else 0
        print(
            f"| {name} | {x['median_ms']:.2f} ms | {y['median_ms']:.2f} ms "
            f"| {ratio:.1f}x | {same} |"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("store", type=Path)
    g.add_argument("--emails", type=int, default=20_000)
    r = sub.add_parser("run")
    r.add_argument("store", type=Path)
    r.add_argument("--samples", type=int, default=5)
    r.add_argument("--only", help="comma list: build,sync,search,tools,startup")
    r.add_argument("--json", type=Path)
    r.add_argument("--index", type=Path, help="keep and reuse the index here")
    c = sub.add_parser("compare")
    c.add_argument("base", help="result file, or several joined by commas")
    c.add_argument("new")
    args = parser.parse_args()
    if args.cmd == "generate":
        generate(args.store.resolve(), args.emails)
    elif args.cmd == "compare":
        compare(args.base, args.new)
    else:
        results = run(args.store.resolve(), args.samples, args.only, args.index)
        if args.json:
            args.json.write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
