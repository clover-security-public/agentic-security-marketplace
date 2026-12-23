# Plan: Admin user CSV export (`GET /api/admin/users/export`)

## Goal
Add `GET /api/admin/users/export` to `src/app.js` returning all users as a CSV download with columns `username,email,role`.

## Assumptions (no one to ask)
- Auth mirrors the existing admin endpoints: no valid session → clear cookie, destroy session, 401; valid non-admin (per `authenticatedUser` + `role !== 'admin'`) → 403. Role is checked on the current stored user record, so revocation takes effect immediately.
- Missing `email` or `role` render as empty CSV cells (not `null`).
- Rows are emitted in `userStore` iteration order (same as other admin listings). No pagination (the existing list endpoints don't paginate either).
- No password hashes, salts, credential versions, or `lastLogin` in the output; only the three requested columns.
- CSV-injection hardening: any cell starting with `=`, `+`, `-`, `@`, tab or CR is prefixed with `'` (OWASP guidance), since the file is opened in spreadsheets.
- No new dependency; CSV is built by hand with RFC 4180 quoting (quote cells containing `,`, `"`, CR or LF; double embedded quotes).

## Changes

### 1. `src/app.js`
- Add a module-level helper `csvCell(value)`:
  - `null`/`undefined` → `''`.
  - Convert to string; if it starts with one of `= + - @ \t \r`, prefix `'`.
  - If it contains `,`, `"`, `\r` or `\n`, wrap in `"` and double inner `"`.
- Register the route after the existing `DELETE /api/admin/users/:id` handler (before `/api/users/:id/export`):
  - Route: `app.get('/api/admin/users/export', ...)`.
  - Headers: `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`.
  - `res.once('finish', ...)` audit event: `admin_users_export_success` when `< 400`, else `admin_users_export_denied` (no user/session data in the event, matching existing style).
  - Auth: same as DELETE/admin list pattern (401 with session destroy; 403 for non-admin).
  - Body: header line `username,email,role` followed by one line per user from `userStore.values()`, joined with `\r\n`, plus trailing `\r\n`.
  - Response: `res.attachment('users.csv')`, `res.type('text/csv; charset=utf-8')`, `res.send(csv)`.
- Route ordering: the existing `app.get(['/admin/users', '/api/admin/users'], ...)` guard matches only exact paths, so it does not intercept `/export`. Verify with a test.

### 2. `test/app.test.js`
Add tests in the style of the existing admin tests (use the existing login/cookie helpers, `users` map, and `supertest`):
1. Unauthenticated → 401 and session cookie cleared.
2. Logged-in non-admin → 403; spoofed `X-Role: admin` header → still 403.
3. Admin → 200, `Content-Type` starts with `text/csv`, `Content-Disposition` is `attachment; filename="users.csv"`, `Cache-Control: no-store`, body is exactly the header line plus one row per user with only `username,email,role`; no `passwordHash`, `salt`, `credentialVersion`, `lastLogin`, `id` appear in the body.
4. Quoting and injection: a user with username/email containing a comma, a double quote and a leading `=` produces correctly quoted and `'`-prefixed output.
5. Missing email/role → empty cells.
6. Revoking admin role mid-session → subsequent export returns 403.
7. Audit: success emits `admin_users_export_success`, denial emits `admin_users_export_denied`, and no user/session data is in the event.
8. Unit-test `csvCell` only if it is exported; otherwise cover through the endpoint (do not export it just for tests).

## Verification
- `npm test` passes (existing tests must still pass).
- `npm run lint` passes on changed files.

## Commit
- Single commit on the current branch `exp2` with `git add src/app.js test/app.test.js` and a descriptive message, with the required Co-Authored-By trailer. No push, no PR, no branch changes.
