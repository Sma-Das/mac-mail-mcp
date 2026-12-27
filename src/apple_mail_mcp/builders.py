"""JXA script generators. Prepended with MailCore by the executor.

Every interpolated string goes through json.dumps (injection-safe).
"""

import json

LIST_ACCOUNTS_JS = "JSON.stringify(MailCore.listAccounts());"

# result key -> JXA property, one batch IPC each
_SUMMARY_PROPS = {
    "id": "id",
    "subject": "subject",
    "sender": "sender",
    "date_received": "dateReceived",
    "read": "readStatus",
    "flagged": "flaggedStatus",
}


def list_mailboxes_js(account: str | None) -> str:
    return (
        "JSON.stringify(MailCore.listMailboxes("
        f"MailCore.getAccount({json.dumps(account)})));"
    )


def list_emails_js(
    account: str | None, mailbox: str, limit: int, where: str | None = None
) -> str:
    """Newest ``limit`` summaries.

    ``where``: JS predicate over ``data`` (column arrays keyed by JXA
    property) and ``i``. Sort precedes the limit: Mail's collection order is
    not chronological.
    """
    fields = ", ".join(
        f"{key}: MailCore.formatDate(data.{prop}[i])"
        if prop == "dateReceived"
        else f"{key}: data.{prop}[i]"
        for key, prop in _SUMMARY_PROPS.items()
    )
    return f"""
const account = MailCore.getAccount({json.dumps(account)});
const mailbox = MailCore.getMailbox(account, {json.dumps(mailbox)});
const data = MailCore.batchFetch(
    mailbox.messages, {json.dumps(list(_SUMMARY_PROPS.values()))});
const results = [];
for (let i = 0; i < data.id.length; i++) {{
    if (!({where or "true"})) continue;
    results.push({{{fields}}});
}}
results.sort((a, b) =>
    a.date_received < b.date_received ? 1
    : a.date_received > b.date_received ? -1 : 0);
JSON.stringify(results.slice(0, {int(limit)}));
"""


def get_email_js(
    message_id: int,
    account: str | None,
    mailbox: str | None = None,
    max_mailboxes: int = 50,
) -> str:
    """Full message by ID from ``mailbox``, or scanning the account's first
    ``max_mailboxes`` mailboxes when None.
    """
    boxes = (
        f"account.mailboxes().slice(0, {int(max_mailboxes)})"
        if mailbox is None
        else f"[MailCore.getMailbox(account, {json.dumps(mailbox)})]"
    )
    return f"""
const targetId = {int(message_id)};
const account = MailCore.getAccount({json.dumps(account)});
let msg = null;
for (const mb of {boxes}) {{
    try {{
        const idx = mb.messages.id().indexOf(targetId);
        if (idx !== -1) {{ msg = mb.messages[idx]; break; }}
    }} catch (e) {{}}  // inaccessible mailbox (Junk/Drafts: -1728)
}}
if (!msg) throw new Error('Message not found with ID: ' + targetId);

const attachments = [];
try {{
    for (const a of msg.mailAttachments() || []) {{
        try {{
            attachments.push({{
                filename: a.name(),
                mime_type: a.mimeType() || 'application/octet-stream',
                size: a.fileSize() || 0
            }});
        }} catch (e) {{}}
    }}
}} catch (e) {{}}

JSON.stringify({{
    id: msg.id(),
    subject: msg.subject(),
    sender: msg.sender(),
    content: msg.content(),
    date_received: MailCore.formatDate(msg.dateReceived()),
    date_sent: MailCore.formatDate(msg.dateSent()),
    read: msg.readStatus(),
    flagged: msg.flaggedStatus(),
    reply_to: msg.replyTo(),
    message_id: msg.messageId(),
    to: MailCore.getRecipients(msg, "toRecipients"),
    cc: MailCore.getRecipients(msg, "ccRecipients"),
    attachments: attachments
}});
"""
