"""
health.py — spots the failures only YOU can fix, and tells you with a banner.

Most errors (network down, API briefly overloaded) fix themselves, so the daemon just retries.
Three don't: the Gmail login expiring, Anthropic API credits running out, and a rejected API
key. Without a banner the agent would sit there silently doing nothing.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import anthropic
from google.auth.exceptions import RefreshError

import db
import notify

ALERT_EVERY_SECONDS = 6 * 3600      # remind about the same unfixed problem at most this often

# problem -> (database key remembering the last banner, title, banner text)
PROBLEMS = {
    "gmail_login": (
        "auth_alert_at",
        "Outreach: Gmail login expired",
        "Sending and reply alerts are stopped until you sign in again. In Terminal: "
        "cd ~/git_project/outreach-agent && .venv/bin/python cli.py auth"),
    "api_credits": (
        "credits_alert_at",
        "Outreach: Anthropic credits empty",
        "No emails can be written until you add credits at console.anthropic.com > Plans & "
        "Billing. It resumes by itself within 30 minutes."),
    "api_key": (
        "api_key_alert_at",
        "Outreach: Anthropic key rejected",
        "No emails can be written. In Terminal: cd ~/git_project/outreach-agent && "
        ".venv/bin/python cli.py set-api-key"),
}


def diagnose(exc: BaseException) -> Optional[str]:
    """Which of the PROBLEMS caused this error? None if it is something that may fix itself."""
    if isinstance(exc, RefreshError):
        return "gmail_login"
    if isinstance(exc, anthropic.APIStatusError):
        text = str(exc).lower()
        if (exc.status_code == 402 or "credit balance is too low" in text
                or "api usage limits" in text):
            return "api_credits"
        if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
            return "api_key"
    return None


def report(exc: BaseException, log: logging.Logger) -> bool:
    """
    If `exc` needs you, log one line, show its banner (throttled) and return True.
    Otherwise do nothing and return False, so the caller can log it however it likes.
    """
    problem = diagnose(exc)
    if problem is None:
        return False
    key, title, message = PROBLEMS[problem]
    log.error("%s (%s)", title, exc.__class__.__name__)
    with db.connect() as conn:
        last = int(db.get_state(conn, key, "0") or 0)
        if time.time() - last < ALERT_EVERY_SECONDS:
            return True
        db.set_state(conn, key, str(int(time.time())))
    notify.priority_alert(title, message)
    return True
