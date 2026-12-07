# Mailbox Architecture

## Ownership

`MailboxService` is the application Interface used by registration and browser
workflows. `mailbox_strategies` owns the immutable provider registry.
`providers/mailbox_*` Modules own provider wire behaviour. Compatibility
facades remain at the top level under ADR-0001.

Each provider adapter declares three independent capabilities:

- message fetch
- OTP polling
- inbox credential readiness

Resolution uses two passes. A named provider wins first; the Microsoft Graph
adapter is a fallback and never needs an exclusion list of other providers.

## Configuration

`MailboxService.create` resolves one immutable `RuntimeConfig` and installs it
for the workflow scope. Provider code reads the current scoped configuration,
not a module snapshot. Tests and callers may inject a separate registry and
runtime configuration.

## Polling errors

`mailbox_errors.mailbox_error_disposition` is the single owner of polling
failure disposition:

- credential or expired-token failures terminate immediately and quarantine
  the mailbox;
- endpoint-unavailable failures terminate the poll and open endpoint cooldown;
- transport and empty-inbox observations remain retryable until the polling
  deadline.

Provider-specific polling remains intentionally different where the remote
protocol differs. ReMail keeps adaptive server-directed polling; Graph,
iCloud and other compatible providers use the shared settle loop. ReMail's wire
contract (orders, batch idempotency, pickup and the `fetch` state machine) is
[remail-api.md](remail-api.md); this file stays about capability and disposition.

## iCloud OTP URLs

The `icloud_url` provider accepts `email----http(s)://host/api/v1/otp?token=...`.
For the `t508708/icloud-mail` OTP API it preserves the supplied URL, including
token encoding and query filters. The API rejects the legacy HTML listing's
`n` parameter, so neither baseline snapshots nor later reads add it. Other
HTML forwarding channels keep their existing listing-limit behavior.
Bare `otp` objects, newest-first arrays and empty arrays use the existing JSON
OTP parser. The gateway's five-hyphen TXT separator must be changed to four
hyphens before import. Use its OTP link, not an inbox sharing-page token.

A request timeout means no complete HTTP response was received within the
request budget. Diagnostics report the budget and whether an explicit proxy
was selected, without printing URLs, mailbox tokens, proxy credentials or codes.
The first polling window can end before a resend while the account's overall
OTP wait continues; a `timeout` line alone is not a final registration result.

## Smailr message reading

`providers/smailr_client.py` reads the mailbox's `INBOX` through the documented
`/api/v1/mailboxes/{id}/mails` and `/api/v1/mails/{id}` endpoints. Junk and
quarantined mail are outside this query. The API key needs `mail:read`; creating
a mailbox alone does not prove that reading mail is authorized. See the
[Smailr API reference](https://smailr.com/app/developer-docs.html).

Smailr text and HTML bodies are normalized to visible text before OTP extraction.
Inline CSS must not cause a visible code to be discarded as formatting noise.
Full detail bodies replace list previews, and recipient display names are parsed
to addresses before the existing recipient check. Timestamp, sender, recipient
and already-used-code checks still apply. Unrecognized list responses raise an
error instead of looking like an empty inbox.

The poller emits `smailr_otp_poll_observation` to the operator and structured
logs on changed observations and periodically while waiting. Counts distinguish
an empty inbox, time filtering, recipient/sender rejection, missing codes and
detail fetch failures; no mail body, OTP, address or API key is included.
`mailbox/mail_otp.py:evaluate_email_otp_candidate` owns both the decision and its
diagnostic reason. The original `email_otp_candidate` interface remains available.
An accepted send request and a poll timeout do not identify which filter or
delivery issue occurred; compare these observations with the same mailbox in
Smailr's web interface.

The registration log reports the server's `email_verification_mode` from the
existing redacted auth summary. A local passwordless flow must not be logged as
`passwordless_signup` when the server says `passwordless_login`; neither the
local flow label nor an accepted send request proves a new account was created.

## Desktop mailbox lookup

`DesktopReadClient` checks the operation's `ok`/`error` before reading a temporary
credential file, both over the resident channel and the one-shot fallback.
`account_not_found` means the account index has no matching row;
`mailbox_credentials_missing` means the row cannot supply a mailbox credential
line. These must not be replaced with a generic missing-temporary-file error.

`RegistrationWorkflowCoordinator` can recover a matching line from the row's
source file and the configured pool files. `MailboxPoolFileStore.EmailForLine`
owns address extraction, including `smailr://`, and lookup uses full normalized
address equality. Cancelling a lookup stops the operation. A ChatGPT login
password and TOTP seed alone do not provide permission to read its iCloud inbox;
single-account SMS uses the manual email-code prompt when required.

## Local deletion

“删除选中” cleans local mailbox pool entries and the SQLite account index, and
archives matching session files under `_deleted`. It does not delete the remote
mailbox or the remote account. `kernel/paths.py:mailbox_pool_files` owns discovery
for both desktop reads and deletion, including the default config pool, legacy
pool names and configured files. The desktop also passes the selected source
paths; these supplement the configured pools rather than replacing them.

Deletion recognizes provider URI prefixes and compares full email addresses.
The compatibility comparison for malformed `@+` aliases is limited to that
legacy form; punctuation in ordinary addresses remains significant. Pool writes
use atomic replacement and preserve the surviving lines' encoding and endings.
Session lookup uses the canonical output directory and indexed JSON path. A file
cleanup failure leaves the account index available for a retry and is reported
to the operator. Partial cleanup across multiple files is possible; this is not
a transaction spanning files and SQLite.

The desktop reports removed pool lines, database rows, archived sessions and
per-record errors, then requests a full refresh. While a backend batch is active,
the delete action asks the operator to finish or cancel that batch first.

## Proxy candidates

`email_registration.mailbox_proxy_enabled` is the Settings checkbox
“启用邮箱收件代理（关闭后直连）”. Turning it off forces mailbox reads,
baseline snapshots and OTP polling to connect directly, ignoring saved mailbox
proxy pools, the operation proxy and HTTP(S)/ALL_PROXY environment settings.
The HTTP providers use explicit empty per-scheme proxy values; the urllib
fallback disables its proxy handler. Gmail IMAP uses a direct socket.
Registration's own proxy configuration is independent. Saved mailbox proxy
values are retained so they can be reused when the checkbox is enabled again.
The missing-key default is enabled for compatibility with existing installs.

When the checkbox is enabled, the existing routing rules apply:

The configured mailbox proxy remains first. When
`email_registration.mailbox_proxy_fallback_to_operation_proxy` is enabled
(default), the operation proxy is appended as a fallback. This is not a claim
that mailbox and registration traffic always share one exit.

When the optional canonical lane `proxy.lanes.mailbox` is declared it is
**authoritative**: `_mailbox_proxy_candidates` returns that pool (plus the
operation-proxy fallback when enabled) instead of the legacy
`mailbox_proxy` / `mailbox_proxy_pool` keys. Absent the canonical lane, the
legacy resolution above is unchanged. See `PROXY_GUIDE.md`.

## Machine-readable contract

The table is checked against executable behaviour. Update code and this table
in the same change when one of these semantics changes.

<!-- mailbox-contract:start -->
| Key | Value |
| --- | --- |
| `provider_resolution` | `specific_then_fallback` |
| `auth_invalid` | `terminal_quarantine` |
| `endpoint_unavailable` | `terminal_cooldown` |
| `other_errors` | `retry_until_deadline` |
| `operation_proxy_fallback_default` | `true` |
| `proxy_order` | `mailbox_proxy,mailbox_proxy_pool,operation_proxy` |
<!-- mailbox-contract:end -->
