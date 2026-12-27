"""Seeded mutation fuzz: no single .emlx may crash parsing or sync.

Email content is attacker-controlled. parse_emlx() must return a
result or None for any input, and sync_from_disk() must finish. On
v0.5.1 this run raised AttributeError / HeaderParseError out of the
parser and aborted sync.
"""

from __future__ import annotations

import random
from pathlib import Path

from apple_mail_mcp.index.disk import EmlxParseError, parse_emlx
from apple_mail_mcp.index.schema import SCHEMA_SQL, create_connection
from apple_mail_mcp.index.sync import sync_from_disk

SEED_MIME = b"""From: =?utf-8?q?A=C3=A9?= <a@b.c>
To: x@y.z, "Q" <q@r.s>
Reply-To: r@s.t
Subject: =?iso-8859-1?q?h=E9llo?=
Date: Tue, 17 Nov 2026 10:00:00 +0000
Received: from x by y; Tue, 17 Nov 2026 10:00:01 +0000
Content-Type: multipart/mixed; boundary="B1"

--B1
Content-Type: text/plain; charset=utf-8
Content-Transfer-Encoding: quoted-printable

hi =C3=A9
--B1
Content-Type: application/pdf; name="r.pdf"
Content-Disposition: attachment; filename*=utf-8''r%C3%A9.pdf
Content-Transfer-Encoding: base64
Content-Length: 12

SGVsbG8gV29ybGQ=
--B1--
"""

TOKENS = [
    b"\xff",
    b"\\ud800",
    b"=?utf-8?b?a?=",
    b"charset=unicode_escape",
    b"charset=bogus",
    b"Content-Length: 99999999999999999999999",
    b"filename*=unicode_escape''%5Cud800",
    b"Date: Mon, 99 Foo 99999999 99:99:99",
    b"Received: ;",
    b"multipart/mixed",
    b"\n\n",
    b";",
]

PLISTS = [
    b'<plist version="1.0"><dict><key>flags</key><integer>17</integer>'
    b"</dict></plist>\n",
    b'<plist version="1.0"><dict><key>date-received</key><real>1e300</real>'
    b"</dict></plist>",
    b"garbage\xff",
    b"",
]


def _mutate(rng: random.Random, data: bytes) -> bytes:
    b = bytearray(data)
    for _ in range(rng.randint(1, 6)):
        op = rng.random()
        i = rng.randrange(len(b) + 1)
        if op < 0.4:
            b[i:i] = rng.choice(TOKENS)
        elif op < 0.6 and len(b) > 2:
            del b[i : min(len(b), i + rng.randint(1, 40))]
        elif op < 0.8:
            b[i:i] = bytes(rng.randrange(256) for _ in range(rng.randint(1, 8)))
        else:
            j = rng.randrange(len(b) + 1)
            b[i:i] = b[j : j + rng.randint(1, 200)]
    return bytes(b)


def test_mutated_emails_never_crash_parse_or_sync(tmp_path: Path):
    rng = random.Random(20261117)
    mail_dir = tmp_path / "V10"
    msgs = mail_dir / "ACCT" / "INBOX.mbox" / "Data" / "Messages"
    msgs.mkdir(parents=True)
    for n in range(400):
        mime = _mutate(rng, SEED_MIME)
        path = msgs / f"{n + 1}.emlx"
        path.write_bytes(
            str(len(mime)).encode() + b"\n" + mime + rng.choice(PLISTS)
        )
        try:
            parse_emlx(path)
        except EmlxParseError:
            pass  # the one documented failure; callers DLQ it

    conn = create_connection(str(tmp_path / "idx.db"))
    conn.executescript(SCHEMA_SQL)
    result = sync_from_disk(conn, mail_dir)  # must not raise
    assert result.added + result.errors > 0
