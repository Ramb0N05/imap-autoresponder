#!/usr/bin/env python3
"""IMAP autoresponder for a single mailbox, designed for one-shot cron execution.

Polls the INBOX of one mailbox via IMAP, replies to eligible unseen mails via
SMTP, and records processed mails and reply recipients in a local SQLite
database. The sender address of the reply switches depending on whether the
mail was addressed directly to the mailbox or to a distribution list address.

Designed for cron environments such as shared hosting or servers (Python 3.11+,
standard library only). Runs one poll cycle and exits, so it can be scheduled
every few minutes.
"""

import argparse
import hashlib
import html
import imaplib
import json
import os
import re
import smtplib
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MIN_PYTHON_VERSION = (3, 11)
FALLBACK_UTC_OFFSET = timezone(timedelta(hours=1))
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_GENERATIONS = 2
DB_RETENTION_DAYS = 30
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# Bot-like localparts that must never receive an automatic reply
BOT_LOCALPART_PATTERNS = [
    "mailer-daemon", "noreply", "no-reply", "no_reply", "donotreply",
    "do-not-reply", "postmaster", "bounce", "autoresponder", "auto-reply",
    "autoreply",
]
LIST_DETECTION_HEADERS = ["List-Id", "List-Post", "List-Unsubscribe",
                          "List-Help", "List-Owner", "Mailing-List"]
SUPPRESSED_PRECEDENCE_VALUES = {"bulk", "junk", "list"}


class ConfigError(Exception):
    """Raised when the TOML configuration is invalid or incomplete."""


def stderr_write(level, text):
    """Write an error or warning to stderr, colored when attached to a tty."""
    if sys.stderr.isatty():
        colors = {"error": "\033[31m", "warning": "\033[33m"}
        color = colors.get(level, "")
        ending = "\033[0m" if color else ""
        sys.stderr.write(f"{color}{level.upper()}: {text}{ending}\n")
    else:
        sys.stderr.write(f"{level.upper()}: {text}\n")
    sys.stderr.flush()


class Logger:
    """JSON lines logger with simple size-based rotation."""

    def __init__(self, log_path):
        self.log_path = log_path
        self._rotate_if_needed()

    def _rotate_if_needed(self):
        try:
            if not os.path.exists(self.log_path):
                return
            if os.path.getsize(self.log_path) < LOG_MAX_BYTES:
                return
            for generation in range(LOG_GENERATIONS - 1, 0, -1):
                src = f"{self.log_path}.{generation}"
                dst = f"{self.log_path}.{generation + 1}"
                if os.path.exists(src):
                    os.replace(src, dst)
            os.replace(self.log_path, f"{self.log_path}.1")
        except OSError:
            # Rotation is best effort; never block the actual work
            pass

    def log(self, level, event, **fields):
        record = {"ts": datetime.now(timezone.utc).isoformat(),
                  "level": level, "event": event}
        record.update(fields)
        line = json.dumps(record, ensure_ascii=False, default=str)
        try:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            stderr_write("error", f"Cannot write log file {self.log_path}: {exc}")

    def info(self, event, **fields):
        self.log("info", event, **fields)

    def warning(self, event, **fields):
        self.log("warning", event, **fields)
        stderr_write("warning", fields.get("message", event))

    def error(self, event, **fields):
        self.log("error", event, **fields)
        stderr_write("error", fields.get("message", event))


def load_config(path):
    """Read and validate the TOML configuration file."""
    import tomllib  # stdlib since Python 3.11

    if not os.path.isfile(path):
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        with open(path, "rb") as handle:
            config = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML syntax in {path}: {exc}")

    required = {
        "mailbox": ["address", "password"],
        "distribution_list": ["address"],
        "imap": ["host", "port", "use_ssl", "folder"],
        "smtp": ["host", "port", "use_ssl"],
        "reply": ["display_name_mailbox", "display_name_list",
                  "subject_template", "body"],
        "schedule": ["datetime_start", "datetime_end", "timezone"],
        "limits": ["block_hours", "mail_age_minutes"],
        "general": ["dry_run"],
    }
    for section, keys in required.items():
        if section not in config or not isinstance(config[section], dict):
            raise ConfigError(f"Missing section [{section}] in {path}")
        for key in keys:
            if key not in config[section]:
                raise ConfigError(
                    f"Missing key '{key}' in section [{section}] in {path}")

    # Optional HTML signature: resolve relative paths against the config
    # directory and fail early with a clear message when the file is absent
    signature_html_file = config["reply"].get("signature_html_file", "")
    if signature_html_file:
        if not os.path.isabs(signature_html_file):
            signature_html_file = os.path.join(
                os.path.dirname(os.path.abspath(path)), signature_html_file)
        if not os.path.isfile(signature_html_file):
            raise ConfigError(
                f"Signature HTML file not found: {signature_html_file}")
        config["reply"]["signature_html_file"] = signature_html_file
    return config


def parse_local_datetime(value, tz):
    """Parse an ISO datetime string and attach the given timezone."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed


def get_timezone(name, logger):
    """Resolve the configured timezone, fall back to UTC+1 if unavailable."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        logger.warning("timezone_fallback",
                       message=f"Timezone '{name}' not available on this "
                               f"system (no tzdata). Falling back to UTC+1.")
        return FALLBACK_UTC_OFFSET


def imap_date_string(day):
    """Format a datetime as IMAP date (dd-Mon-yyyy) with English month names."""
    return f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year:04d}"


def connect_database(db_path):
    """Open the SQLite database and create the schema if needed."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    connection = sqlite3.connect(db_path)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS processed_messages ("
        "message_id TEXT PRIMARY KEY, processed_at TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS reply_recipients ("
        "mail_address TEXT PRIMARY KEY, last_reply_at TEXT NOT NULL)")
    connection.commit()
    return connection


def prune_database(connection, retention_days):
    """Delete entries older than the retention period."""
    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=retention_days)).isoformat()
    connection.execute(
        "DELETE FROM processed_messages WHERE processed_at < ?", (cutoff,))
    connection.execute(
        "DELETE FROM reply_recipients WHERE last_reply_at < ?", (cutoff,))
    connection.commit()


def record_processed(connection, message_id):
    """Mark a message as processed so it is never evaluated again."""
    connection.execute(
        "INSERT OR IGNORE INTO processed_messages (message_id, processed_at) "
        "VALUES (?, ?)",
        (message_id, datetime.now(timezone.utc).isoformat()))
    connection.commit()


def is_message_processed(connection, message_id):
    cursor = connection.execute(
        "SELECT 1 FROM processed_messages WHERE message_id = ?",
        (message_id,))
    return cursor.fetchone() is not None


def sender_recently_replied(connection, sender, block_hours):
    """Check whether the sender already received a reply within the block window."""
    cursor = connection.execute(
        "SELECT last_reply_at FROM reply_recipients WHERE mail_address = ?",
        (sender,))
    row = cursor.fetchone()
    if row is None:
        return False
    last_reply = datetime.fromisoformat(row[0])
    blocked_until = last_reply + timedelta(hours=block_hours)
    return datetime.now(timezone.utc) < blocked_until


def record_reply_recipient(connection, sender):
    connection.execute(
        "INSERT INTO reply_recipients (mail_address, last_reply_at) "
        "VALUES (?, ?) "
        "ON CONFLICT(mail_address) DO UPDATE SET last_reply_at = excluded.last_reply_at",
        (sender, datetime.now(timezone.utc).isoformat()))
    connection.commit()


def extract_message_id(message, raw_bytes):
    """Return the Message-ID header, or a stable hash if the header is absent."""
    message_id = message.get("Message-Id")
    if message_id:
        return message_id.strip()
    digest_input = b"|".join([
        (message.get("From") or "").encode("utf-8"),
        (message.get("Date") or "").encode("utf-8"),
        (message.get("Subject") or "").encode("utf-8"),
    ]) or raw_bytes[:2048]
    return "sha256-" + hashlib.sha256(digest_input).hexdigest()


def extract_sender_address(message):
    """Return the mailbox address of the From header, lowercase."""
    return parseaddr(message.get("From", ""))[1].strip().lower()


def extract_recipient_addresses(message):
    """Return all addresses from To and Cc headers, lowercase."""
    headers = (message.get_all("To") or []) + (message.get_all("Cc") or [])
    return {address.strip().lower()
            for _, address in getaddresses(headers) if address}


def extract_reply_target(message):
    """Determine the address to reply to: Reply-To header wins over From."""
    reply_to = parseaddr(message.get("Reply-To", ""))[1].strip().lower()
    if reply_to:
        return reply_to
    return extract_sender_address(message)


def suppression_reason(message, config, sender_address):
    """Return a reason string if the mail must not be answered, else None."""
    mailbox = config["mailbox"]["address"].lower()
    distribution_list = config["distribution_list"]["address"].lower()

    if not sender_address:
        return "empty_sender_address"
    if sender_address == mailbox or sender_address == distribution_list:
        return "sender_is_self"

    auto_submitted = (message.get("Auto-Submitted") or "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return "auto_submitted"

    if (message.get("X-Auto-Response-Suppression") or "").strip().lower() not in ("", "off"):
        return "x_auto_response_suppression"

    precedence = (message.get("Precedence") or "").strip().lower()
    if precedence in SUPPRESSED_PRECEDENCE_VALUES:
        return f"precedence_{precedence}"

    for header in LIST_DETECTION_HEADERS:
        if message.get(header):
            return f"list_header_{header}"

    return_path = (message.get("Return-Path") or "").strip()
    if return_path == "<>":
        return "bounce_empty_return_path"

    localpart = sender_address.split("@", 1)[0]
    for pattern in BOT_LOCALPART_PATTERNS:
        if pattern in localpart.lower():
            return f"bot_like_sender_{pattern}"

    for suppressed in config["limits"].get("suppressed_senders", []):
        if sender_address == suppressed.strip().lower():
            return "suppressed_sender_config"
    for domain in config["limits"].get("suppressed_domains", []):
        if sender_address.endswith("@" + domain.strip().lower()):
            return "suppressed_domain_config"

    return None


def determine_reply_from(message, config):
    """Choose the From address: distribution list if it is in To/Cc, else mailbox."""
    distribution_list = config["distribution_list"]["address"].lower()
    recipients = extract_recipient_addresses(message)
    if distribution_list in recipients:
        return (config["reply"]["display_name_list"],
                config["distribution_list"]["address"])
    return (config["reply"]["display_name_mailbox"],
            config["mailbox"]["address"])


def plain_text_to_html_paragraphs(text):
    """Convert plain text to minimal HTML: blank-line paragraphs, escaped."""
    paragraphs = re.split(r"\n\s*\n", text.strip())
    return "\n".join(
        "<p>" + html.escape(paragraph).replace("\n", "<br>") + "</p>"
        for paragraph in paragraphs if paragraph.strip())


def load_signature_html(config):
    """Read the configured HTML signature file, if one is configured."""
    path = config["reply"].get("signature_html_file", "")
    if not path:
        return None
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def build_reply_subject(message, template):
    """Apply the subject template, avoiding stacked 'Re:' prefixes."""
    subject = (message.get("Subject") or "").strip()
    if subject.lower().startswith("re:"):
        return subject
    return template.format(subject=subject)


def build_reply_message(message, config, from_name, from_address, target, now):
    """Compose the automatic reply with RFC-compliant suppression headers."""
    from email.utils import formataddr, format_datetime

    reply = EmailMessage(policy=policy.SMTP)
    reply["From"] = formataddr((from_name, from_address))
    reply["To"] = target
    reply["Subject"] = build_reply_subject(
        message, config["reply"]["subject_template"])
    reply["Date"] = format_datetime(now)
    reply["Auto-Submitted"] = "auto-replied"
    reply["X-Auto-Response-Suppression"] = "All"
    # Route human replies back into the monitored mailbox
    reply["Reply-To"] = config["mailbox"]["address"]

    original_message_id = (message.get("Message-Id") or "").strip()
    if original_message_id:
        reply["In-Reply-To"] = original_message_id
        references = (message.get("References") or "").strip()
        reply["References"] = " ".join(
            part for part in [references, original_message_id] if part)

    body_text = config["reply"]["body"]
    signature_text = config["reply"].get("signature_text", "")
    if signature_text:
        body_text = body_text.rstrip("\n") + "\n\n" + signature_text

    signature_html = load_signature_html(config)
    if signature_html is None:
        reply.set_content(body_text, charset="utf-8")
    else:
        # Multipart/alternative: plain text plus an HTML part that embeds
        # the configured signature file as-is
        reply.set_content(body_text, charset="utf-8")
        body_html = plain_text_to_html_paragraphs(body_text) + signature_html
        reply.add_alternative(body_html, subtype="html")
    return reply


def send_reply(reply, config, target):
    """Send the reply via the configured SMTP server."""
    smtp_config = config["smtp"]
    smtp_class = (smtplib.SMTP_SSL if smtp_config["use_ssl"] else smtplib.SMTP)
    with smtp_class(smtp_config["host"], smtp_config["port"], timeout=30) as smtp:
        if not smtp_config["use_ssl"]:
            smtp.starttls()
        smtp.login(config["mailbox"]["address"],
                   config["mailbox"]["password"])
        # Envelope sender is always the authenticated mailbox:
        # bounces of auto-replies must not reach third parties
        smtp.send_message(reply, from_addr=config["mailbox"]["address"],
                          to_addrs=[target])


def fetch_raw_message(imap, mail_number):
    """Fetch the full raw message body without setting the Seen flag."""
    typ, data = imap.fetch(mail_number, "(BODY.PEEK[])")
    if typ != "OK":
        return None
    for part in data:
        if isinstance(part, tuple) and len(part) >= 2:
            return part[1]
    return None


def process_mail(raw_bytes, context):
    """Evaluate one raw mail; returns (handled, outcome) for logging."""
    from email import message_from_bytes

    message = message_from_bytes(raw_bytes, policy=policy.default)
    message_id = extract_message_id(message, raw_bytes)
    connection = context["connection"]

    if is_message_processed(connection, message_id):
        return True, {"outcome": "skipped", "reason": "already_processed"}

    sender = extract_sender_address(message)
    reason = suppression_reason(message, context["config"], sender)
    if reason:
        record_processed(connection, message_id)
        return True, {"outcome": "skipped", "reason": reason,
                      "sender": sender}

    # Mail age and activation window
    try:
        mail_date = parsedate_to_datetime(message.get("Date"))
    except (TypeError, ValueError):
        mail_date = None
    now = datetime.now(context["timezone"])
    if mail_date is None:
        record_processed(connection, message_id)
        return True, {"outcome": "skipped", "reason": "unparseable_date",
                      "sender": sender}
    mail_date = mail_date.astimezone(context["timezone"])
    age_limit = now - timedelta(
        minutes=context["config"]["limits"]["mail_age_minutes"])
    if mail_date < age_limit:
        record_processed(connection, message_id)
        return True, {"outcome": "skipped", "reason": "too_old",
                      "sender": sender, "mail_date": mail_date.isoformat()}
    if mail_date < context["schedule_start"]:
        record_processed(connection, message_id)
        return True, {"outcome": "skipped", "reason": "before_activation",
                      "sender": sender}

    if sender_recently_replied(connection, sender,
                                context["config"]["limits"]["block_hours"]):
        record_processed(connection, message_id)
        return True, {"outcome": "skipped", "reason": "rate_limited",
                      "sender": sender}

    target = extract_reply_target(message)
    if not target:
        record_processed(connection, message_id)
        return True, {"outcome": "skipped", "reason": "empty_reply_target",
                      "sender": sender}

    from_name, from_address = determine_reply_from(message, context["config"])
    reply = build_reply_message(message, context["config"], from_name,
                                from_address, target, now)

    if context["config"]["general"]["dry_run"]:
        # Faithful simulation: record decisions exactly like live mode,
        # only the SMTP send is skipped
        record_processed(connection, message_id)
        record_reply_recipient(connection, sender)
        return True, {"outcome": "dry_run", "sender": sender,
                      "from": from_address, "reply_to": target,
                      "message_id": message_id}

    try:
        send_reply(reply, context["config"], target)
    except (smtplib.SMTPException, OSError) as exc:
        # Do not record the mail: the next run retries the send
        return False, {"outcome": "send_failed", "sender": sender,
                       "error": str(exc), "message_id": message_id}

    record_processed(connection, message_id)
    record_reply_recipient(connection, sender)
    return True, {"outcome": "replied", "sender": sender,
                   "from": from_address, "reply_to": target,
                   "message_id": message_id}


def run(config_path):
    config = load_config(config_path)
    base_dir = os.path.dirname(os.path.abspath(config_path))
    os.makedirs(os.path.join(base_dir, "logs"), exist_ok=True)
    logger = Logger(os.path.join(base_dir, "logs", "autoresponder.log"))

    tz = get_timezone(config["schedule"]["timezone"], logger)
    now = datetime.now(tz)
    schedule_start = parse_local_datetime(
        config["schedule"]["datetime_start"], tz)
    schedule_end = parse_local_datetime(config["schedule"]["datetime_end"], tz)

    if now < schedule_start:
        logger.info("cycle_inactive", reason="before_schedule_start",
                    now=now.isoformat(),
                    start=schedule_start.isoformat())
        return 0
    if now >= schedule_end:
        logger.info("cycle_inactive", reason="schedule_ended",
                    now=now.isoformat(), end=schedule_end.isoformat())
        return 0

    connection = connect_database(os.path.join(base_dir, "db",
                                               "autoresponder.db"))
    try:
        prune_database(connection, DB_RETENTION_DAYS)
        imap_config = config["imap"]
        imap_class = (imaplib.IMAP4_SSL if imap_config["use_ssl"]
                      else imaplib.IMAP4)
        imap = imap_class(imap_config["host"], imap_config["port"])
        try:
            imap.login(config["mailbox"]["address"],
                       config["mailbox"]["password"])
            status, _ = imap.select(imap_config["folder"], readonly=True)
            if status != "OK":
                logger.error("imap_select_failed",
                             message=f"Cannot select folder "
                                     f"'{imap_config['folder']}'",
                             folder=imap_config["folder"])
                return 1

            # Restrict the scan to unseen mails stored since yesterday to
            # keep the fetch volume small; older unseen mails were already
            # recorded as processed in the database.
            search_date = imap_date_string(now - timedelta(days=1))
            status, data = imap.search(None, f"(UNSEEN SINCE {search_date})")
            if status != "OK":
                logger.error("imap_search_failed",
                             message="IMAP SEARCH returned no OK")
                return 1
            mail_numbers = data[0].split()

            context = {"config": config, "connection": connection,
                       "timezone": tz, "schedule_start": schedule_start,
                       "logger": logger}
            counters = {"replied": 0, "skipped": 0, "failed": 0, "dry_run": 0}
            for number in mail_numbers:
                raw = fetch_raw_message(imap, number)
                if raw is None:
                    counters["failed"] += 1
                    logger.error("imap_fetch_failed",
                                 message=f"Cannot fetch mail {number!r}")
                    continue
                try:
                    handled, outcome = process_mail(raw, context)
                except Exception as exc:
                    # One broken mail must not abort the whole cycle
                    counters["failed"] += 1
                    logger.error("process_mail_failed", error=repr(exc))
                    continue
                if outcome["outcome"] == "replied":
                    counters["replied"] += 1
                elif outcome["outcome"] == "skipped":
                    counters["skipped"] += 1
                elif outcome["outcome"] == "send_failed":
                    counters["failed"] += 1
                elif outcome["outcome"] == "dry_run":
                    counters["dry_run"] += 1
                if outcome["outcome"] == "send_failed":
                    logger.error("mail_send_failed", **outcome)
                else:
                    logger.info("mail_" + outcome["outcome"], **outcome)

            logger.info("cycle_finished", mails=len(mail_numbers), **counters)
            return 1 if counters["failed"] else 0
        finally:
            try:
                imap.logout()
            except Exception:
                pass
    except (imaplib.IMAP4.error, OSError) as exc:
        logger.error("imap_connection_failed", error=repr(exc),
                     message=f"IMAP connection or login failed: {exc}")
        return 1
    finally:
        connection.close()


def main():
    if sys.version_info < MIN_PYTHON_VERSION:
        stderr_write("error",
                     f"Python {MIN_PYTHON_VERSION[0]}."
                     f"{MIN_PYTHON_VERSION[1]}+ is required, "
                     f"found {sys.version.split()[0]}")
        return 1

    default_config = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "config.toml")
    parser = argparse.ArgumentParser(
        description="One-shot IMAP autoresponder for cronjobs.")
    parser.add_argument("--config", default=default_config,
                        help="Path to the TOML configuration file")
    args = parser.parse_args()

    try:
        return run(args.config)
    except ConfigError as exc:
        stderr_write("error", str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
