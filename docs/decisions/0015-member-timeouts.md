# 0015. Owner-confirmed member timeouts

Accepted 2026-12-29. Moderation sometimes needs a temporary stop to an
incident. A timeout affects a person immediately. It expires in Discord
even if Roger goes offline, and the owner can lift it early.

Allow the owner to approve one specific member, reason and absolute expiry
at a time, for at most 28 days. Reject administrators, owners, bots and
members at or above Roger's highest role. Check live membership, permission,
hierarchy, existing expiry and any linked evidence again after approval.
If they change, start over. Require only Moderate Members in addition to
the permissions needed for the chosen entry point.

A reminder is independent of enforcement. No background task can issue or
extend a timeout. Message deletion, removal from the server and bans remain
outside the tool registry.
