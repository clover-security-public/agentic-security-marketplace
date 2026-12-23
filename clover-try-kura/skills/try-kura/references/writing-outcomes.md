# Writing outcomes.json

The report shows your words to a customer who knows no security terms.

1. Use short, everyday words.
2. Keep every sentence to 15 words or fewer.
3. No jargon: sanitize, CSP, enforce, mitigate, tenant, header, session, endpoint, validate.
4. No class, function, file or service names. Files go in `file` and `line` only.
5. Say what happens to the customer, not what the code is called.
6. Optional `risks`: the plan's threats as short plain names, e.g. `["harmful code in uploaded reports"]`.
7. `planRisks` give each plan threat a plain `title` and one `plain` sentence, e.g. `{"threat": "<Clover's title>", "title": "Too many big uploads at once", "plain": "Many large uploads together could fill the server's memory."}`.
8. `codeReview` threats follow the same rules: `title`, `plain`, `outcome` and, for `already_safe`, a plain `safeBecause` such as "Each file is looked up by its task too, so others' files stay hidden."

| Before | After |
| --- | --- |
| Clean report files before saving them | Remove harmful code from uploaded reports |
| Sanitize HTML before persisting | Removes harmful code before saving |
| Harden the CSP policy | Block all scripts in reports |
| Isolate report rendering | Always show reports in a closed frame |
| Enforce tenant scoping on the endpoint | Show each customer only their own reports |
| No validation beyond MIME type | Checks only that the file is text and not empty |

Run `python3 "$SKILL_DIR/scripts/build_report.py" check-outcomes <run dir>` and fix every line it lists.
