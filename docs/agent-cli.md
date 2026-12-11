# shpindex-agent: manage a phone's library from the command line

`shpindex-agent` (spec §21.9) pins books to, and evicts books from, a phone. It
only records intent; the app acts on it the next time it is opened. It needs
Python 3.13 and `httpx`, not a database or server settings
(`uv run shpindex-agent …` in this repo, or `pipx install .`).

## Create the token (owner flow)

Create an **agent** token as the owner, using a device token (the web UI's
agent-token page, or the API):

```
curl -s -X POST "$SHPINDEX_URL/v1/tokens" \
  -H "Authorization: Bearer <owner-device-token>" \
  -H "Content-Type: application/json" \
  -d '{"kind": "agent", "name": "phone librarian"}'
```

The secret (`bks_…`) is shown once. Save it to a protected file:

```
mkdir -p ~/.config/shpindex && umask 077
printf '%s\n' 'bks_…' > ~/.config/shpindex/agent-token
```

## Configuration

| Variable | Meaning |
| --- | --- |
| `SHPINDEX_URL` | Server URL. Plain `http` is refused except to loopback. |
| `SHPINDEX_TOKEN_FILE` | Token file (default `~/.config/shpindex/agent-token`); warns if group/other readable. |
| `SHPINDEX_TOKEN` | The token itself; wins over the file. |

The token is never printed or logged, including with `--verbose`, and is not
sent to a different origin if the server redirects.

## Commands

All commands accept `--json`. Commands that touch a device take
`--device NAME|PREFIX|ID`; without it the only supported iOS device is used
(with several, they are listed and the command stops). Books are given as IDs
or **exact** titles; an ambiguous or unknown title lists candidates and
nothing is sent.

```
shpindex-agent devices                       # name, platform, supported, last report
shpindex-agent library                       # pinned / evicted / on-device books
shpindex-agent pin "Dune" "Hyperion"         # keep on the phone (downloads at next app open)
shpindex-agent evict "Dune"                  # remove from the PHONE only
shpindex-agent clear "Dune"                  # drop the pin/evict intent; touches no file
shpindex-agent status ["Dune" …]             # pending until app foreground → outcome + reason
shpindex-agent activity [--limit 20]         # recent intents and device reports
```

**`evict` removes a book from the phone, not from the library.** Positions,
highlights and notes are kept, and the book stays on the server. The CLI has no
command that deletes books.

Each `pin`/`evict`/`clear` reads the library first and sends `base_rev` from
that read with a fresh idempotency key per item, in batches of 100. It prints
`applied`, `conflict`, `gone` or `rejected` per item; conflicts are reported,
never retried (run the command again to decide afresh). `429` is waited out
for up to 30 s. A device that has not reported yet is shown as "pending until
app foreground".

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success; every item applied. |
| 1 | Some items were not applied (conflict, gone, rejected). |
| 2 | Usage, configuration, unresolved title/device, network or server error. |

## Failure statuses and redaction

If a batch fails, each item reports `not_applied` (the server refused the whole request), `unknown` (the request may have reached the server; the op_id is shown, so check `status` before re-running) or `not_attempted` (an earlier batch failed). Retries reuse the same op_ids. Server-provided text is redacted of the token and any `Bearer` value before printing, and argument errors never echo argument values.
