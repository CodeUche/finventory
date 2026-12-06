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

Refunds, voids and store credit are safer: a second person approves money going back, and card refunds show as pending until the provider confirms. Delivery charges now carry VAT with the goods, and the total is the same on every screen. Purchases handle VAT you cannot claim and goods received before the invoice, and withholding tax is worked out before VAT. Cheques wait in undeposited funds until they are banked.
