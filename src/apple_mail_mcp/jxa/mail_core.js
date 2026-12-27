// Injected ahead of every JXA script.
const Mail = Application("Mail");

const MailCore = {
    // null/"" = first account
    getAccount(name) {
        if (name) return Mail.accounts.byName(name);
        const accounts = Mail.accounts();
        if (accounts.length === 0) {
            throw new Error("No mail accounts configured");
        }
        return accounts[0];
    },

    // Exact name, then alias group, then case-insensitive. Aliases mirror
    // envelope_direct._ALIAS_GROUPS.
    getMailbox(account, name) {
        try {
            const mb = account.mailboxes.byName(name);
            mb.name(); // force evaluation: surfaces -1728 here
            return mb;
        } catch (_) {}

        const aliases = [
            ["INBOX", "Inbox"],
            ["Sent", "Sent Items", "Sent Messages", "Sent Mail"],
            ["Trash", "Deleted Items", "Deleted Messages", "Bin"],
            ["Drafts", "Draft"],
            ["Junk", "Junk Email", "Spam"],
            ["Archive", "All Mail"],
        ];
        const lower = name.toLowerCase();
        const names = account.mailboxes.name();
        const group =
            aliases.find((g) => g.some((a) => a.toLowerCase() === lower)) || [];
        const actual =
            group.find((alt) => names.includes(alt)) ||
            names.find((n) => n.toLowerCase() === lower);
        // No match: byName(name) raises the standard error on first use.
        return account.mailboxes.byName(actual || name);
    },

    // One IPC per property, not per message (~87x faster).
    batchFetch(msgs, props) {
        const result = {};
        for (const prop of props) {
            result[prop] = msgs[prop]();
        }
        return result;
    },

    // Best-effort: [] rather than failing the whole message fetch.
    getRecipients(message, property) {
        try {
            const recipients = message[property];
            const names = recipients.name();
            return recipients.address().map((address, i) => ({
                name: names[i] || "",
                address: address || "",
            }));
        } catch (e) {
            return [];
        }
    },

    today() {
        return MailCore.daysAgo(0);
    },

    // Local midnight N days ago
    daysAgo(days) {
        const d = new Date();
        d.setDate(d.getDate() - days);
        d.setHours(0, 0, 0, 0);
        return d;
    },

    formatDate(date) {
        return date instanceof Date ? date.toISOString() : null;
    },

    listAccounts() {
        const ids = Mail.accounts.id();
        return Mail.accounts.name().map((name, i) => ({ name, id: ids[i] }));
    },

    listMailboxes(account) {
        const unread = account.mailboxes.unreadCount();
        return account.mailboxes
            .name()
            .map((name, i) => ({ name, unreadCount: unread[i] }));
    },
};
