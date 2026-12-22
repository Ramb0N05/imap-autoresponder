# imap-autoresponder

> This software and its documentation were generated with the assistance of AI.

A one-shot IMAP autoresponder for cron environments. It polls the INBOX of a mailbox via IMAP, replies to eligible unseen mails via SMTP, and exits. Because it runs a single poll cycle per invocation, it fits any scheduler: a system crontab or the cron job manager of a hosting control panel.

It works with any mail provider that offers standard IMAP and SMTP with SSL/TLS. Only the Python standard library is used, so nothing has to be installed.

## Why

Many mail providers offer a built-in out-of-office/autoresponder feature, but most of them only trigger when the mailbox address itself appears in the To or Cc header of the incoming mail. Mail that reaches the mailbox through a distribution list or group alias (where the list address is in To/Cc, not the mailbox address) does not trigger those responders.

This script solves that: it decides per mail which address to reply from, based on the To/Cc headers, and applies its own reply logic independent of any provider feature.

## Features

- Processes only unseen mails in the INBOX. Mails you read yourself get no automatic reply.
- At most one automatic reply per sender within a configurable block window (default: 12 hours).
- Reply sender switching: if the configured distribution list address appears in To or Cc, the reply is sent From the list address, otherwise From the mailbox address.
- The Reply-To header of the reply always points to the mailbox, so human replies land where they are monitored.
- RFC-compliant silence for: Auto-Submitted headers (except "no"), X-Auto-Response-Suppression, Precedence bulk/junk/list, list/mailing list headers, bounces (empty Return-Path), bot-like sender addresses (mailer-daemon, noreply, postmaster and similar) and the mailbox's own addresses.
- Active only inside a configurable time window; every run outside the window exits immediately without touching the mailbox.
- Incoming mails are left untouched (no flags, no moves). Processed mails are tracked by Message-ID in a local SQLite database.
- Optional signature: plain text and/or an HTML signature file. With an HTML signature the reply becomes multipart/alternative (plain text plus HTML part).
- Plain text or multipart/alternative replies, UTF-8.
- JSON line logging with size-based rotation; errors additionally go to stderr so a cron daemon mails them.
- Exit code 0 on success, 1 on operational errors (login failure, send failure).

## Requirements

- Python 3.11 or newer (uses tomllib from the standard library)
- A mailbox reachable via IMAP with SSL or STARTTLS
- An SMTP server for authenticated submission (SSL or STARTTLS)
- No third-party packages

## Installation

```bash
git clone https://github.com/Ramb0N05/imap-autoresponder.git
cd imap-autoresponder
cp config.example.toml config.toml
$EDITOR config.toml
```

Place the folder outside any web-accessible document root. The script folder will contain your config (with credentials) plus runtime state, so it should not be served by a webserver.

## Configuration

All settings live in config.toml. The table below lists every key; the example file contains the same keys with explanatory comments.

| Key | Meaning |
|---|---|
| general.dry_run | true = evaluate and log decisions, but never send anything (test mode) |
| mailbox.address / mailbox.password | the monitored mailbox; the same credentials are used for IMAP and SMTP |
| distribution_list.address | distribution list or group alias address used for the From switching; set to "" if unused |
| imap.host / port / use_ssl / folder | incoming server: port 993 with use_ssl = true, or port 143 with use_ssl = false (STARTTLS) |
| smtp.host / port / use_ssl | outgoing server: port 587 with use_ssl = false (STARTTLS), or port 465 with use_ssl = true |
| reply.display_name_mailbox / display_name_list | display names for the From header, depending on the incoming mail |
| reply.subject_template | reply subject; {subject} is replaced, stacked "Re:" prefixes are avoided |
| reply.body | plain text reply body (UTF-8) |
| reply.signature_text | optional plain text signature, appended to the body with a blank line |
| reply.signature_html_file | optional HTML signature file; relative paths resolve against the config folder. When set, replies are multipart/alternative. A missing file makes the script refuse to start with an explicit error |
| schedule.datetime_start / datetime_end | activation window, ISO datetimes in the configured timezone |
| schedule.timezone | IANA timezone for the window; falls back to UTC+1 with a logged warning when the host lacks timezone data |
| limits.block_hours | maximum one reply per sender within this many hours |
| limits.mail_age_minutes | mails older than this are ignored; keep clearly above the cron interval so temporary failures can be retried |
| limits.suppressed_senders / suppressed_domains | optional exact addresses / domains that never receive a reply |

Notes on the signature HTML file: it can be a fragment or a full HTML document; its content is embedded 1:1. Use inline styles (<p style="...">), since most mail clients strip <style> blocks.

## Scheduling

System crontab example (every 2 minutes):

```
*/2 * * * * /usr/bin/python3 /path/to/imap_autoresponder.py
```

The script accepts an optional --config argument if your config lives elsewhere:

```
*/2 * * * * /usr/bin/python3 /path/to/imap_autoresponder.py --config /etc/autoresponder/config.toml
```

In hosting control panels with a cron job manager, select the Python interpreter, enter the absolute script path and choose the smallest available interval. Use exclusive execution if the panel offers it (the script also keeps a database, so overlapping runs would be harmless, but parallel instances waste resources). Keep mail_age_minutes clearly above the interval.

## Testing

1. Keep general.dry_run = true for the first runs. Dry run evaluates mails and records decisions exactly like the live mode, but never sends anything.
2. Run the script once manually: `python3 imap_autoresponder.py`. Expected: no output on success, entries in logs/autoresponder.log of type mail_dry_run.
3. Send a test mail from an external address directly to the mailbox, run again: the log shows from = your mailbox address.
4. Send a test mail to the distribution list address, run again: the log shows from = the list address.
5. Send a second test mail within the block window: the log shows rate_limited.
6. When everything matches: set dry_run = false, delete the db folder (resets the test state) and let the cron job run.

Note: dry run writes the same database entries as live mode, so test senders are blocked for block_hours afterwards; deleting the db folder resets that.

## Operation

- Each run writes a cycle_finished line to logs/autoresponder.log with counters (replied/skipped/failed/dry_run).
- Skipped mails are logged with the decision reason (already_processed, rate_limited, too_old, auto_submitted, list_header_*, and others).
- Failed sends are not recorded as processed; the next run retries them.
- Outside the schedule window every run logs cycle_inactive and does nothing, so the cron job can stay enabled year-round.
- The database prunes entries older than 30 days automatically.

## Troubleshooting

| Symptom | Meaning / action |
|---|---|
| Cron mail with `IMAP connection or login failed` | check mailbox address and password in config.toml |
| Cron mail with `mail_send_failed` | SMTP submission failed; check credentials and whether your provider accepts the chosen From address for this account |
| `cycle_inactive` in the log | schedule window not started yet or already over |
| No reply to a mail | look for the skipped reason in the log; common causes are rate_limited (block window) or sender_is_self |
| `Signature HTML file not found` at startup | the configured signature file is missing; the script refuses to run until fixed |

## Limitations

- One mailbox per config. For multiple mailboxes, run several instances with separate --config files and folders.
- Only the configured IMAP folder (default INBOX) is processed.
- The 12-hour block window (and mail age) are evaluated per sender address, not per thread.
- plain text body plus optional HTML signature: the HTML part is generated from the plain text body; there is no separate HTML body template.

## License

Released under the 0BSD license. See LICENSE for details.
