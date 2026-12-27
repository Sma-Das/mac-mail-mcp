"""Generated JXA, run for real in node against a stub Mail.app; osascript
output handling.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from apple_mail_mcp.builders import (
    LIST_ACCOUNTS_JS,
    get_email_js,
    list_emails_js,
    list_mailboxes_js,
)
from apple_mail_mcp.executor import JXAError, execute_with_core
from apple_mail_mcp.jxa import MAIL_CORE_JS

# Collections answer a property call with one array (batch fetch), as JXA
# does; "Junk" throws like an inaccessible mailbox.
STUB = """
const column = (items, get) => () => items.map(get);
const mail = (id, subject, date, read, flagged) => {
  const people = (list) => ({
    name: () => list.map((p) => p[0]), address: () => list.map((p) => p[1]),
  });
  return {
    id: () => id, subject: () => subject, sender: () => 'a@example.com',
    dateReceived: () => new Date(date), dateSent: () => new Date(date),
    readStatus: () => read, flaggedStatus: () => flagged,
    content: () => 'body', replyTo: () => '', messageId: () => '<m@x>',
    toRecipients: people([['Me', 'me@example.com']]),
    ccRecipients: people([[null, 'cc@example.com']]),
    mailAttachments: () => [
      { name: () => 'a.pdf', mimeType: () => null, fileSize: () => 7 },
      { name: () => { throw new Error('gone'); } },
    ],
  };
};
const collection = (items) => {
  const c = [...items];
  for (const p of ['id', 'subject', 'sender', 'dateReceived', 'readStatus',
                   'flaggedStatus']) c[p] = column(items, (m) => m[p]());
  return c;
};
const box = (name, items) => ({
  name: () => name, unreadCount: () => items.length,
  messages: name === 'Junk'
    ? { id: () => { throw new Error('-1728'); } } : collection(items),
});
const missing = { name: () => { throw new Error("Can't get object. (-1728)"); },
                  get messages() { throw new Error("Can't get object."); } };
const boxes = [
  box('Junk', []),
  box('INBOX', [
    mail(1, 'old', '2020-01-01', false, false),
    mail(2, 'new', '2026-01-01', true, false),
    mail(3, 'mid', '2023-01-01', false, true),
  ]),
  box('Sent Items', [mail(9, 'sent', '2024-01-01', true, false)]),
];
// Function.name is read-only to assignment
const named = (f, value) => Object.defineProperty(f, 'name', { value });
const mailboxes = () => boxes;
mailboxes.byName = (n) => boxes.find((b) => b.name() === n) || missing;
named(mailboxes, () => boxes.map((b) => b.name()));
mailboxes.unreadCount = () => boxes.map((b) => b.unreadCount());
const acct = { name: () => 'Say "hi"\\\\', id: () => 'U-1', mailboxes };
const accounts = () => [acct];
accounts.byName = (n) => {
  if (n !== acct.name()) throw new Error('wrong account ' + n);
  return acct;
};
named(accounts, () => [acct.name()]);
accounts.id = () => ['U-1'];
const Application = () => ({ accounts });
"""
NAME = 'Say "hi"\\'  # must survive interpolation


def run(script: str):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    done = subprocess.run(
        [node, "-p", f"{STUB}\n{MAIL_CORE_JS}\n{script}"],
        capture_output=True,
        text=True,
    )
    if done.returncode:
        raise JXAError(done.stderr)
    return json.loads(done.stdout)


def test_list_accounts():
    assert run(LIST_ACCOUNTS_JS) == [{"name": NAME, "id": "U-1"}]


@pytest.mark.parametrize("account", [NAME, None])
def test_list_mailboxes(account):
    assert [m["name"] for m in run(list_mailboxes_js(account))] == [
        "Junk",
        "INBOX",
        "Sent Items",
    ]


@pytest.mark.parametrize(
    "limit, where, expected",
    [
        (50, None, [2, 3, 1]),
        (1, None, [2]),  # sorted before the limit, not first found
        (50, "data.readStatus[i] === false", [3, 1]),
        (50, "data.dateReceived[i] >= MailCore.daysAgo(0)", []),
    ],
)
def test_list_emails(limit, where, expected):
    rows = run(list_emails_js(NAME, "inbox", limit, where))
    assert [r["id"] for r in rows] == expected
    if 3 in expected:
        row = next(r for r in rows if r["id"] == 3)
        assert row == {
            "id": 3,
            "subject": "mid",
            "sender": "a@example.com",
            "date_received": "2023-01-01T00:00:00.000Z",
            "read": False,
            "flagged": True,
        }


@pytest.mark.parametrize("mailbox", ["Sent", None])  # alias; full scan
def test_get_email(mailbox):
    email = run(get_email_js(9, NAME, mailbox))
    assert email["subject"] == "sent"
    assert email["to"] == [{"name": "Me", "address": "me@example.com"}]
    assert email["cc"] == [{"name": "", "address": "cc@example.com"}]
    assert email["attachments"] == [
        {
            "filename": "a.pdf",
            "mime_type": "application/octet-stream",
            "size": 7,
        }
    ]


@pytest.mark.parametrize(
    "script",
    [
        get_email_js(9, NAME, "INBOX"),
        get_email_js(404, NAME),
        get_email_js(9, NAME, max_mailboxes=2),
    ],
)
def test_get_email_not_found(script):
    with pytest.raises(JXAError, match="Message not found with ID"):
        run(script)


def test_output_parsing(monkeypatch):
    out = {"value": '{"key": "value"}'}
    monkeypatch.setattr(
        "apple_mail_mcp.executor.run_jxa", lambda *_: out["value"]
    )
    assert execute_with_core("x") == {"key": "value"}
    for bad in ("", "not json", 'Debug: x\n{"data": 1}', "x" * 1000):
        out["value"] = bad
        with pytest.raises(JXAError, match="Failed to parse JXA") as exc:
            execute_with_core("x")
        assert exc.value.stderr == bad
        assert len(str(exc.value)) < 700
