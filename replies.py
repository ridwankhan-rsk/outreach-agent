"""
replies.py — watch the Gmail inbox for answers to our emails.

Each poll (every ~60 s) does this:
  1. Ask Gmail for messages from other people received in the last few days.
  2. Skip any we've already processed (the `replies` table remembers every message id).
  3. For each new one:
       - bounce notice?          -> mark lead 'bounced', add to suppression list
       - not in one of our threads -> record as 'unrelated' and ignore
       - auto-reply / out of office -> ignore
       - otherwise ask Claude to classify it:
            needs_response -> PRIORITY alert + a suggested reply drafted in your voice
            decline        -> quiet notice, follow-ups cancelled
            stop_request   -> sender added to suppression list, follow-ups cancelled

If Claude can't be reached (no API credits, network down) you are STILL alerted at once. The
reply is stored as 'pending', follow-ups to that person are held, and it is sorted later.
"""
from __future__ import annotations

import json
import logging
import re

import config
import db
import gmail_client
import guard
import health
import notify
import voice

log = logging.getLogger("outreach.replies")

_BOUNCE_SENDER = re.compile(r"mailer-daemon|postmaster", re.I)
_AUTO_SUBJECT = re.compile(r"^(automatic reply|auto[- ]?reply|out of office|undeliverable)", re.I)

PENDING = "pending"                                    # reply received, not yet classified
_PENDING_REASON = "replied; waiting to be sorted"      # lead status note while that is so


def _record(conn, msg: dict, lead_id, classification: str, suggested: str = "") -> None:
    conn.execute(
        "INSERT INTO replies(lead_id,gmail_message_id,thread_id,sender,snippet,body,"
        "classification,suggested_reply,received_at) VALUES(?,?,?,?,?,?,?,?,?) "
        # a 'pending' reply is stored first and updated once it has been classified
        "ON CONFLICT(gmail_message_id) DO UPDATE SET "
        "classification=excluded.classification, suggested_reply=excluded.suggested_reply",
        (lead_id, msg["id"], msg["threadId"], msg["sender"], msg["snippet"], msg["body"],
         classification, suggested, msg["internal_ts"] or db.now()),
    )


def _handle_bounce(conn, msg: dict) -> None:
    """A bounce names the failed address somewhere in its text; find which lead it was."""
    recent = conn.execute(
        "SELECT id,email FROM leads WHERE status='sent'"
    ).fetchall()
    text = (msg["body"] + " " + msg["snippet"]).lower()
    for lead in recent:
        if lead["email"] in text:
            db.set_lead_status(conn, lead["id"], "bounced", "delivery failed")
            db.suppress(conn, lead["email"], "bounced")
            log.info("bounce for %s", lead["email"])
            _record(conn, msg, lead["id"], "bounce")
            guard.bounce_check(conn)             # may auto-pause everything
            return
    _record(conn, msg, None, "bounce")


def poll_once() -> int:
    """Check for new replies. Returns how many new messages were processed."""
    inbound = gmail_client.recent_inbound()
    processed = 0
    with db.connect() as conn:
        known = {r["gmail_message_id"] for r in conn.execute("SELECT gmail_message_id FROM replies")}
        cutoff = db.now() - config.REPLY_WATCH_DAYS * 86400
        # thread id -> lead id, for every thread we started recently
        threads = {
            r["thread_id"]: r["lead_id"]
            for r in conn.execute("SELECT thread_id,lead_id FROM sends WHERE sent_at>?", (cutoff,))
        }
        for item in inbound:
            if item["id"] in known:
                continue
            msg = gmail_client.fetch_message(item["id"])
            processed += 1

            if _BOUNCE_SENDER.search(msg["sender"]):
                _handle_bounce(conn, msg)
                continue

            lead_id = threads.get(msg["threadId"])
            if lead_id is None:
                _record(conn, msg, None, "unrelated")     # remember it so we skip it next time
                continue

            if msg["auto"] or _AUTO_SUBJECT.search(msg["subject"]):
                _record(conn, msg, lead_id, "auto_reply")
                continue

            lead = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
            try:
                verdict = voice.classify_reply(msg["body"])
            except Exception as exc:
                log.warning("could not classify reply from %s: %s", lead["email"], exc)
                _hold(conn, lead, msg)                    # alert you now, sort it later
                health.report(exc, log)
                continue
            _apply(conn, lead, msg, verdict)
        _retry_pending(conn)
    return processed


def _who(lead) -> str:
    name = lead["name"] or lead["email"]
    return name + (f" ({lead['org']})" if lead["org"] else "")


def _apply(conn, lead, msg: dict, verdict: dict) -> None:
    """Act on a classified reply."""
    lead_id, category = lead["id"], verdict["category"]
    name = lead["name"] or lead["email"]
    log.info("reply from %s classified %s (%s)", lead["email"], category, verdict["reason"])

    if category == "needs_response":
        db.set_lead_status(conn, lead_id, "replied", verdict["reason"])
        suggested = _suggest(conn, lead, msg)
        _record(conn, msg, lead_id, category, suggested)
        conn.commit()                              # save before the (slow) alert
        text = msg["body"][:500] or msg["snippet"]
        if suggested and re.search(r"\battach", suggested, re.I):
            text = "Attach your resume before replying. " + text    # I can't attach it for you
        notify.priority_alert(
            f"Reply from {_who(lead)}",
            text,
            thread_id=msg["threadId"],
            suggested_reply=suggested or None,
        )
        return
    if category == "stop_request":
        db.set_lead_status(conn, lead_id, "suppressed", "asked to stop")
        db.suppress(conn, lead["email"], "asked to stop")
        _record(conn, msg, lead_id, category)
        notify.quiet_notice("Removed from outreach", f"{name} asked not to be contacted.")
    elif category == "decline":
        db.set_lead_status(conn, lead_id, "declined", verdict["reason"])
        _record(conn, msg, lead_id, category)
        notify.quiet_notice(f"Declined: {name}", msg["body"][:150])
    else:                                          # auto_reply
        # Not a real answer after all: lift the hold, if _hold() put one on.
        conn.execute("UPDATE leads SET status='sent', status_reason='' "
                     "WHERE id=? AND status_reason=?", (lead_id, _PENDING_REASON))
        _record(conn, msg, lead_id, "auto_reply")
    conn.commit()


def _hold(conn, lead, msg: dict) -> None:
    """
    A reply arrived but can't be classified right now. Store it, stop any follow-up to this
    person (they answered; we don't yet know what they said), and alert you immediately.
    """
    conn.execute("UPDATE leads SET status='replied', status_reason=? WHERE id=? AND status='sent'",
                 (_PENDING_REASON, lead["id"]))
    _record(conn, msg, lead["id"], PENDING)
    db.set_state(conn, "pending_retry_at", str(db.now()))      # first retry after a full wait
    conn.commit()                                  # saved first, so you are alerted only once
    notify.priority_alert(
        f"Reply from {_who(lead)}",
        "Not sorted yet, please read it. " + (msg["body"][:400] or msg["snippet"]),
        thread_id=msg["threadId"],
    )


def _retry_pending(conn) -> None:
    """Every PENDING_REPLY_RETRY_SECONDS, try again to classify the replies that are on hold."""
    rows = conn.execute(
        "SELECT * FROM replies WHERE classification=? ORDER BY received_at", (PENDING,)
    ).fetchall()
    last = int(db.get_state(conn, "pending_retry_at", "0") or 0)
    if not rows or db.now() - last < config.PENDING_REPLY_RETRY_SECONDS:
        return
    db.set_state(conn, "pending_retry_at", str(db.now()))
    conn.commit()
    for row in rows:
        lead = conn.execute("SELECT * FROM leads WHERE id=?", (row["lead_id"],)).fetchone()
        try:
            verdict = voice.classify_reply(row["body"])
        except Exception as exc:
            if health.report(exc, log):
                return                             # account problem: the others would fail too
            key = f"classify_failures:{row['gmail_message_id']}"
            failures = int(db.get_state(conn, key, "0")) + 1
            db.set_state(conn, key, str(failures))
            if failures >= config.PENDING_REPLY_MAX_FAILURES:
                # You were already alerted and the hold stays, so stop paying for retries.
                conn.execute("UPDATE replies SET classification='unsorted' WHERE id=?",
                             (row["id"],))
            conn.commit()
            log.warning("still cannot classify reply from %s: %s", lead["email"], exc)
            continue
        msg = {"id": row["gmail_message_id"], "threadId": row["thread_id"],
               "sender": row["sender"], "snippet": row["snippet"], "body": row["body"],
               "internal_ts": row["received_at"]}
        _apply(conn, lead, msg, verdict)


def _suggest(conn, lead, msg: dict) -> str:
    """Draft a reply for you. Failure here must never block the alert."""
    try:
        campaign = guard.load_campaigns(only_enabled=False).get(lead["campaign"], {})
        original = conn.execute(
            "SELECT body FROM sends WHERE lead_id=? ORDER BY sent_at LIMIT 1", (lead["id"],)
        ).fetchone()
        return voice.suggest_reply(
            campaign, json.loads(lead["data_json"]), original["body"] if original else "", msg["body"]
        )
    except Exception as exc:
        log.warning("could not draft suggested reply: %s", exc)
        return ""
