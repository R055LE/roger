# 0013. Keep task progress separately from chat

Accepted 2026-12-29. An interrupted request can outlive its chat history and a
Discord change can succeed before the final model response fails.

Keep open owner tasks until resolved. Prune drafts, completed and cancelled
tasks after 30 days. Keep only a short objective, next steps, decisions, action
receipts and references. The existing chat and audit windows still apply.
Restored copies need pruning on startup just like the live DB.

Claim a reminder before sending. An interrupted delivery is visible for manual
review and never retried automatically. A reminder only opens a conversation.
No approvals survive a request. A fresh snapshot and a check against past
actions prevent an exact retry from repeating a completed change.
