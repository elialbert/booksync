---
id: 0033
title: Client disconnect mid-request logs a traceback
owner: codex (coordinator t1b)
depends-on: none
branch: task/0033-client-disconnect-log
---

# 0033 Bug: ClientDisconnect logs a full traceback

From the shpindex #38 review (P3). When a client drops a connection mid-body (e.g. a
cancelled upload), `starlette.requests.ClientDisconnect` propagates through
`budget_middleware` (src/booksync/auth/request_budgets.py, wired in src/booksync/main.py)
and uvicorn logs it as an unhandled exception with a traceback.

## Work
- Catch `ClientDisconnect` in `budget_middleware` (release any budget/slot it holds as
  today), log one INFO/WARNING line without a traceback, and return without a response body
  (or a 499-style close). Do not swallow other exceptions.
- Check whether the upload/spool path needs the same handling (cleanup of partial temp files
  must still run).

## Tests
A test that simulates a disconnect mid-body (e.g. an ASGI receive that returns
`http.disconnect`) and asserts: no exception escapes, budget is released, partial upload
temp files are cleaned up, and no traceback is logged (caplog).
