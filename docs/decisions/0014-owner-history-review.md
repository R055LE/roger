# 0014. Read history on demand in private interactions

Accepted 2026-12-29. This narrows §2.1's content restriction. Investigating
an incident needs surrounding messages and links. The model has no use for
those bodies and must never receive them through the browser.

Use [Discord's independent HTTP access](https://docs.discord.com/developers/events/gateway#http-restrictions)
only after the operator enables Message Content on the application. Keep
all privileged gateway intents off. The application permission is broader
than a single request. Enforce the actual scope in the private UI, with no
history tool in any model registry.

Read at most 100 messages per navigation, one channel or thread at a time.
Require current access for both owner and bot, including private thread
membership or moderation permission. Never join, unarchive or grant access.
Only ephemeral responses carry excerpts. Keep IDs for navigation and
evidence. Never store excerpts, send them to models or log exceptions
containing payloads. An inaccessible source may make saved evidence unusable.
