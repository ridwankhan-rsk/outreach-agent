"""
daemon.py — the always-on loop. Started at login by launchd (see com.ridwan.outreach.plist).

Every few seconds it checks two timers:
  * every POLL_REPLIES_SECONDS  -> look for replies (and alert you)
  * every SEND_CHECK_SECONDS    -> see whether it's time to send the next email

"Active whenever you use the laptop": launchd starts this at login, and the loop simply stops
making progress while the Mac sleeps (time passes, then the next tick catches up). It does not
send anything outside the weekday send window (9 am-8 pm Eastern) (see config.py), so waking the laptop at 2 am
won't cause a burst of mail.
"""
from __future__ import annotations

import fcntl
import logging
import sys
import threading
import time

import config
import db
import engine
import health
import intake
import notify
import replies

_intake_running = threading.Event()
EMPTY_QUEUE_ALERT_EVERY_SECONDS = 24 * 3600


def warn_if_queue_empty(summary: dict) -> None:
    """
    Intake found nothing new AND nothing is waiting to send: the agent would just go quiet, so
    say so (at most once a day) instead of leaving you to wonder why nothing is going out.
    """
    if summary["added"]:
        return
    with db.connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM leads WHERE status='new'").fetchone()[0]:
            return
        last = int(db.get_state(conn, "empty_queue_alert_at", "0") or 0)
        if time.time() - last < EMPTY_QUEUE_ALERT_EVERY_SECONDS:
            return
        db.set_state(conn, "empty_queue_alert_at", str(int(time.time())))
    notify.quiet_notice(
        "Outreach: nothing queued",
        "No leads are waiting and Hacker News has no new matches. Add contacts with "
        "cli.py add-leads, or wait for next month's thread.")


def _intake_job() -> None:
    """Find new leads on Hacker News. Runs in its own thread so a slow pass never delays
    reply checks or sends."""
    log = logging.getLogger("outreach.daemon")
    try:
        s = intake.run_once()
        log.info("intake: %s scanned=%d added=%d skipped=%s",
                 s["thread"], s["scanned"], s["added"], s["skipped"])
        if s["added"]:
            notify.quiet_notice(
                "Outreach intake",
                f"Added {s['added']} new lead(s) from Hacker News. They send after a "
                f"{config.INTAKE_GRACE_HOURS_MIN}-{config.INTAKE_GRACE_HOURS_MAX}h grace period; "
                "remove any in the portal.")
        warn_if_queue_empty(s)
    except Exception as exc:
        handle_cycle_error(exc, log)
    finally:
        _intake_running.clear()


def handle_cycle_error(exc: Exception, log: logging.Logger) -> None:
    """
    Called when a send, poll or intake pass raises. Problems only YOU can fix (expired Gmail
    login, empty API credits, rejected API key) get a banner, see health.py. Anything else is
    logged with its traceback and retried.
    """
    if not health.report(exc, log):
        log.error("cycle failed; will retry", exc_info=exc)


def retry_delay(base: int, failures: int, cap: int) -> int:
    """Seconds to wait before the next attempt: doubles after each failure in a row."""
    return min(base * 2 ** min(failures, 12), max(base, cap))


def run_job(job, failures: int, log: logging.Logger) -> int:
    """Run one pass. Returns the new count of failures in a row (0 after a success)."""
    try:
        job()
        return 0
    except Exception as exc:
        # Never let one bad pass (network down, API hiccup) kill the daemon.
        handle_cycle_error(exc, log)
        return failures + 1


def _setup_logging() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(config.LOG_PATH), logging.StreamHandler(sys.stdout)],
    )


def _single_instance():
    """Hold an exclusive file lock so two daemons can never run (and double-send)."""
    fh = open(config.LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Another outreach daemon is already running.")
    return fh  # keep a reference so the lock stays held


def run_forever(dry_run: bool = False) -> None:
    _setup_logging()
    log = logging.getLogger("outreach.daemon")
    _lock = _single_instance()  # noqa: F841
    log.info("daemon started (dry_run=%s)", dry_run)
    import portal
    portal.start_in_background()       # local-only upload page; open it with `cli.py portal`

    def poll() -> None:
        n = replies.poll_once()
        if n:
            log.info("processed %d new inbound messages", n)

    def send() -> None:
        log.info("send cycle: %s", engine.send_cycle(dry_run=dry_run))

    last_poll = last_send = last_intake = 0.0
    poll_failures = send_failures = 0
    while True:
        now = time.time()
        if (config.INTAKE_ENABLED and not _intake_running.is_set()
                and now - last_intake >= config.INTAKE_CHECK_SECONDS):
            last_intake = now
            _intake_running.set()
            threading.Thread(target=_intake_job, daemon=True).start()
        if now - last_poll >= retry_delay(config.POLL_REPLIES_SECONDS, poll_failures,
                                          config.POLL_BACKOFF_MAX_SECONDS):
            last_poll = now
            poll_failures = run_job(poll, poll_failures, log)
        if now - last_send >= retry_delay(config.SEND_CHECK_SECONDS, send_failures,
                                          config.SEND_BACKOFF_MAX_SECONDS):
            last_send = now
            send_failures = run_job(send, send_failures, log)
        time.sleep(5)


if __name__ == "__main__":
    run_forever()
