What installed desktop apps show in the "update available" dialog.

Write it for the person using the app, in plain language: what changed for
them, not what changed in the code. Keep it to a few sentences — this text
appears in a small dialog box.

If this file is left unchanged from the last release, CI falls back to the
subject line of the commit being released, which reads like engineering notes.
Editing this file before a release is the difference between a user seeing
"Bills can now be paid in parts, and the dashboard loads faster" and
"fix(bills): partial payment allocation + N+1 on dashboard tiles".

---

Returns now take the returned goods off what the customer owes, and invoices and receipts show a Returns line. Products with VAT ticked and no VAT class now charge the standard 7.5%. Closing a year locks it, and bank reconciliation only completes when it balances. A slow save no longer creates the invoice twice, receipts no longer print the web address, and partner figures are clearer.
