# Security policy

## Reporting a vulnerability

Please do not open a public issue. Use GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
on this repository, with steps to reproduce and the version or commit you
tested. You should get an answer within a week.

## Supported versions

Only the latest release on `main` receives fixes.

## What this project does not do

This is a matching engine and its gateway, not an exchange. Before putting it
anywhere reachable from the internet, know that the gateway has:

- **No authentication.** The `account` in a request is trusted as given; any
  client can place or cancel orders for any account. A real deployment puts
  an authenticating proxy or an auth layer in front and derives the account
  from the credential, never from the request body.
- **No risk checks or balances.** Nothing stops an account from buying what
  it cannot pay for; that belongs to a ledger/risk service in front of the
  sequencer.
- **No rate limiting by default** beyond a bounded queue per market, which
  returns 503 when full rather than growing without bound. `ME_RATE_LIMIT` limits
  orders per account, but the account is taken on trust, so it guards against a
  runaway client, not a hostile one.
- **No TLS.** Terminate it at a proxy.

Some features widen what an unauthenticated caller can see or do. They are off
unless configured:

- `ME_ACCOUNT_API=1` adds a per-account execution feed, open-order and status
  queries, fills, mass cancel and a cancel timer. None of them authenticates the account: enabling it
  lets any caller watch and cancel any account's orders.
- `ME_ADMIN_TOKEN` adds the operator routes: market mode and rules, blocking
  accounts, cancelling a whole market and a live feed of every account's events.
  They are protected by that one
  shared secret. It is compared in constant time, but sent in clear without a
  TLS proxy, is not rate limited and leaves no record of who used it.

Two things are always on and worth knowing:

- Resending an order with its `client_order_id` returns the first order's full
  answer to whoever sends that account, id and identical order, even with
  `ME_ACCOUNT_API` off. A different order under a used id is rejected and shows
  nothing. A common order with a guessable id can still be guessed, so use
  unguessable ids (a UUID).
- `/metrics` shows per-market activity, without account data.

`matching-engine export` prints every account's orders; treat its output like
the data directory.

The WAL and snapshot files are checksummed against corruption, not signed
against tampering: anyone who can write to the data directory can rewrite
history. Protect it with filesystem permissions.
