"""
The background job that keeps a mirrored email thread current in Slack.

One function serves the first fill, later emails and retries: it posts
whatever the Slack thread is missing. It never writes to the Gmail Thread, and
it writes to its own mirror row field by field, so a Stop pressed on the form
while it runs is not overwritten.
"""

import time

import frappe
from frappe.utils import cint
from frappe.utils.file_lock import LockTimeoutError

from frappe_slack_connector.gmail_mirror import MIRROR, MIRROR_MESSAGE, is_enabled, is_switched_on
from frappe_slack_connector.gmail_mirror.messages import (
    parent_blocks,
    parent_text,
    reply_blocks,
    reply_text,
    sorted_emails,
)
from frappe_slack_connector.gmail_mirror.slack import (
    FATAL_ERRORS,
    PROBLEM_MESSAGES,
    channel_problem,
    mirror_client,
    slack_error_code,
)
from frappe_slack_connector.helpers.error import generate_error_log
from frappe_slack_connector.helpers.locks import job_lock

POST_JOB = "frappe_slack_connector.gmail_mirror.job.post_missing"
# Seconds a run waits for an earlier run of the same mirror
LOCK_TIMEOUT = 600
# Slack allows about one message a second per channel
POST_INTERVAL_SECONDS = 1
# Failed runs in a row after which a mirror stops retrying by itself
MAX_RETRIES = 5
ERROR_TEXT_LIMIT = 500
# The fallback text of a message carries email text. Slack shows it in notifications, not in
# the channel, where the blocks are shown. Without parse="none" a bare URL in it becomes a link
UNPARSED = {"mrkdwn": False, "parse": "none", "unfurl_links": False, "unfurl_media": False}
SWITCHED_OFF_TEXT = "Mirroring was switched off before every email was posted."
# Length of the mirror's "permalink" field
PERMALINK_LIMIT = 500


class MirrorCannotContinue(Exception):
    """A condition that trying again will not change; the message is shown to the user."""


def enqueue_post(mirror: str, after_commit: bool = False, scheduled: bool = False) -> None:
    """Queue a run for the mirror: at once, or when the current transaction has been committed."""
    if after_commit:
        frappe.db.after_commit.add(lambda: _enqueue(mirror, scheduled))
    else:
        _enqueue(mirror, scheduled)


def _enqueue(mirror: str, scheduled: bool) -> None:
    try:
        # No job id: the lock serialises runs and a surplus run finds nothing to do, while
        # dropping a duplicate would lose an email that arrives during a run
        frappe.enqueue(POST_JOB, queue="long", mirror=mirror, scheduled=scheduled)
    except Exception as exc:
        # Left to the retry schedule: with neither a queued run nor a recorded failure the
        # mirror would sit idle until the next email. No rollback: in an after-commit
        # callback it would drop the callbacks still waiting
        _fail(mirror, exc, scheduled=False, rollback=False)


def retry_pending() -> None:
    """Scheduler entry: run again every active mirror whose last run failed."""
    if not is_enabled():
        return
    for mirror in frappe.get_all(MIRROR, filters={"status": "Active", "retry_count": [">", 0]}, pluck="name"):
        enqueue_post(mirror, scheduled=True)


def post_missing(mirror: str, scheduled: bool = False) -> None:
    """
    Post to Slack whatever the mirror's thread is missing. Never raises: a
    failure is recorded on the mirror. ``scheduled`` marks a run started by the
    retry schedule; only those count towards MAX_RETRIES.
    """
    if not is_enabled():
        return
    recorded = False
    try:
        with job_lock(f"gmail_mirror_{mirror}", LOCK_TIMEOUT):
            try:
                _post_missing(mirror)
            except Exception as exc:
                # Before the lock is released: once it is free a later run may succeed,
                # and a failure written after that would overwrite its result
                recorded = True
                _fail(mirror, exc, scheduled)
    except Exception as exc:
        # The lock itself: it could not be taken (the wait for an earlier run timed out)
        # or released. A failure of the run was recorded above and is not counted again
        if not recorded:
            _fail(mirror, exc, scheduled)


def _fail(mirror: str, exc: Exception, scheduled: bool, rollback: bool = True) -> None:
    """Record a failed run on the mirror. Never raises: what cannot be recorded is logged."""
    try:
        if rollback:
            frappe.db.rollback()
        _record_failure(mirror, exc, scheduled)
    except Exception as record_exc:
        generate_error_log("Gmail thread mirror: could not record a failure", exception=record_exc)


def _post_missing(mirror: str) -> None:
    state = frappe.db.get_value(
        MIRROR,
        mirror,
        ["gmail_thread", "channel_id", "channel_name", "thread_ts", "permalink", "status", "retry_count", "last_error"],
        as_dict=True,
    )
    if not state or state.status != "Active":
        return
    if not frappe.db.exists("Gmail Thread", state.gmail_thread):
        raise MirrorCannotContinue("The email thread no longer exists.")

    client = mirror_client()
    # Checked on every run: the channel may have been archived, left or shared with another organisation since
    problem = channel_problem(client, state.channel_id)
    if problem:
        raise MirrorCannotContinue(PROBLEM_MESSAGES[problem].format(state.channel_name or state.channel_id))

    doc = frappe.get_doc("Gmail Thread", state.gmail_thread)
    thread_ts = state.thread_ts
    posted_parent = not thread_ts
    if not thread_ts:
        # The channel check above may have waited out a rate limit
        if not _may_post(mirror):
            return _leave_for_later(mirror)
        response = client.chat_postMessage(
            channel=state.channel_id,
            text=parent_text(doc),
            blocks=parent_blocks(doc),
            **UNPARSED,
        )
        thread_ts = response["ts"]
        # Must not be lost: without it the next run would post a second parent message
        _write(mirror, {"thread_ts": thread_ts})
    if not state.permalink:
        _note_permalink(client, mirror, state.channel_id, thread_ts, log_failure=posted_parent)

    posted_in_this_run = False
    while True:
        posted = frappe.get_all(MIRROR_MESSAGE, filters={"parent": mirror, "parenttype": MIRROR}, pluck="email_key")
        missing = [email for email in sorted_emails(doc) if email.name not in posted]
        if not missing:
            break
        for email in missing:
            if posted_in_this_run:
                time.sleep(POST_INTERVAL_SECONDS)
            # Stop may have been pressed since the last post, the pause included
            if not _may_post(mirror):
                return _leave_for_later(mirror)
            response = client.chat_postMessage(
                channel=state.channel_id,
                thread_ts=thread_ts,
                text=reply_text(email),
                blocks=reply_blocks(email),
                **UNPARSED,
            )
            posted_in_this_run = True
            posted.append(email.name)
            frappe.get_doc(
                {
                    "doctype": MIRROR_MESSAGE,
                    "parent": mirror,
                    "parenttype": MIRROR,
                    "parentfield": "messages",
                    "idx": len(posted),
                    "email_key": email.name,
                    "slack_ts": response["ts"],
                }
            ).insert(ignore_permissions=True)
            # Committed per email: a later failure must not make this one post again
            frappe.db.commit()  # nosemgrep
        # Emails that synced while this run was posting
        doc = frappe.get_doc("Gmail Thread", state.gmail_thread)

    # Everything is posted. Looked at afresh, not as read when the run began: a run that
    # gave up waiting for this one may have marked the mirror meanwhile
    frappe.db.commit()  # nosemgrep
    now = frappe.db.get_value(MIRROR, mirror, ["retry_count", "last_error"], as_dict=True)
    if now and (cint(now.retry_count) or now.last_error):
        _write(mirror, {"retry_count": 0, "last_error": ""}, while_active=True)


def _note_permalink(client, mirror: str, channel_id: str, thread_ts: str, log_failure: bool) -> None:
    """
    Keep the link to the Slack thread, for whoever shows the mirror's state. Asked for
    once, here, so that showing the state never has to call Slack. The mirror works
    without it: if no link is kept, the next run asks again. Only the run that posted
    the parent message logs why; a link that Slack never gives, or that cannot be stored,
    would otherwise add an Error Log entry with every email.
    """
    try:
        permalink = client.chat_getPermalink(channel=channel_id, message_ts=thread_ts).get("permalink")
    except Exception as exc:
        if log_failure:
            generate_error_log(
                "Gmail thread mirror: could not get the link to the Slack thread",
                message=f"Mirror {mirror}",
                exception=exc,
            )
        return
    # Shown as a link later: nothing but a web address that fits the field is kept
    if not isinstance(permalink, str) or not permalink.startswith("https://") or len(permalink) > PERMALINK_LIMIT:
        return
    try:
        _write(mirror, {"permalink": permalink})
    except Exception as exc:
        # Nothing of this run is waiting in the transaction: _write commits before it writes
        frappe.db.rollback()
        if log_failure:
            generate_error_log(
                "Gmail thread mirror: could not store the link to the Slack thread",
                message=f"Mirror {mirror}",
                exception=exc,
            )


def _write(mirror: str, values: dict, while_active: bool = False) -> None:
    """
    Change the mirror in a transaction that has read nothing before. With snapshot
    isolation the database refuses to write a row that someone else changed after this
    transaction first read it, and a run reads the mirror long before it writes it.
    """
    frappe.db.commit()  # nosemgrep
    target = {"name": mirror, "status": "Active"} if while_active else mirror
    frappe.db.set_value(MIRROR, target, values, update_modified=False)
    frappe.db.commit()  # nosemgrep


def _leave_for_later(mirror: str) -> None:
    """
    The run stops early. After a Stop nothing is left to do. After the feature was
    switched off the mirror is still Active with emails unposted, and nothing would run
    it again when the feature comes back (Start and Retry refuse an Active mirror), so it
    is marked for the retry schedule, which does nothing while the feature is off.
    """
    state = frappe.db.get_value(MIRROR, mirror, ["status", "retry_count"], as_dict=True)
    if state and state.status == "Active" and not cint(state.retry_count):
        _write(mirror, {"retry_count": 1, "last_error": SWITCHED_OFF_TEXT}, while_active=True)


def _may_post(mirror: str) -> bool:
    """Asked before every message: the mirror may have been stopped, or the feature switched off, since the last."""
    # A new transaction first: the one in progress cannot see what was committed after it began
    frappe.db.commit()  # nosemgrep
    return is_switched_on() and frappe.db.get_value(MIRROR, mirror, "status") == "Active"


def _record_failure(mirror: str, exc: Exception, scheduled: bool) -> None:
    """
    Note a failed run on the mirror. A failure that trying again cannot fix
    fails the mirror at once. Any other marks the mirror for the retry
    schedule, which runs it again until MAX_RETRIES of its runs in a row have
    failed. Runs started by an arriving email do not count: several emails
    during a short outage must not use up the retries within seconds. Nor does
    a run that waited too long for the lock, since the run holding it is alive.
    """
    generate_error_log("Gmail thread mirror: posting to Slack failed", message=f"Mirror {mirror}", exception=exc)
    # A locking read, the first statement after the rollback: it sees the row as it is now
    # and holds it until the commit below, so a Stop cannot slip in between
    state = frappe.db.get_value(
        MIRROR, mirror, ["status", "retry_count", "channel_name"], as_dict=True, for_update=True
    )
    # Stopped (or deleted) while the run was failing: leave it as the user set it
    if not state or state.status != "Active":
        return
    values = {"last_error": _error_text(exc, state.channel_name)}
    if isinstance(exc, MirrorCannotContinue) or slack_error_code(exc) in FATAL_ERRORS:
        values["status"] = "Failed"
    elif scheduled and not isinstance(exc, LockTimeoutError):
        values["retry_count"] = cint(state.retry_count) + 1
        if values["retry_count"] >= MAX_RETRIES:
            values["status"] = "Failed"
    else:
        values["retry_count"] = max(cint(state.retry_count), 1)
    # Only while it is still Active: a Stop committed since the read above stands
    frappe.db.set_value(MIRROR, {"name": mirror, "status": "Active"}, values, update_modified=False)
    frappe.db.commit()  # nosemgrep


def _error_text(exc: Exception, channel_name: str | None) -> str:
    """The reason shown on the Gmail Thread form."""
    if isinstance(exc, LockTimeoutError):
        return "Timed out waiting for an earlier run of this mirror."
    code = slack_error_code(exc)
    if code in PROBLEM_MESSAGES:
        return PROBLEM_MESSAGES[code].format(channel_name or "")
    if code:
        return f"Slack error: {code}"
    return (str(exc) or type(exc).__name__)[:ERROR_TEXT_LIMIT]
