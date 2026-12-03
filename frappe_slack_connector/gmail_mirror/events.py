"""Document event handlers for the Gmail thread mirror."""

from functools import partial

import frappe

from frappe_slack_connector.gmail_mirror import MIRROR, SETTING, is_gmail_thread_installed, is_switched_on
from frappe_slack_connector.gmail_mirror.job import enqueue_post
from frappe_slack_connector.helpers.error import generate_error_log


def on_thread_update(doc, method=None) -> None:
    """
    Gmail Thread on_update: once the save is committed, queue the post job for the
    thread's active mirror.

    This runs inside the Gmail sync's save of the thread, so it changes nothing on the
    document and never raises: an error here would make the sync skip the email it is
    saving. The mirror is looked up after the commit, not here: the sync's transaction
    cannot see a mirror that was started or retried after it began.
    """
    try:
        if is_switched_on():
            frappe.db.after_commit.add(partial(_queue_active_mirrors, {"gmail_thread": doc.name}))
    except Exception as exc:
        generate_error_log("Gmail thread mirror: could not queue new emails", exception=exc)


def on_settings_update(doc, method=None) -> None:
    """
    Slack Settings on_update: when mirroring is switched on, run every active mirror.
    While it was off, nothing was queued for the emails that arrived and a run that had
    been queued did nothing, and nothing else would make those mirrors catch up.
    """
    try:
        if doc.get(SETTING) and doc.has_value_changed(SETTING) and is_gmail_thread_installed():
            frappe.db.after_commit.add(partial(_queue_active_mirrors, {}))
    except Exception as exc:
        generate_error_log("Gmail thread mirror: could not queue the mirrors to catch up", exception=exc)


def _queue_active_mirrors(filters: dict) -> None:
    """Runs after a commit. Never raises: the error would reach whoever committed."""
    try:
        for mirror in frappe.get_all(MIRROR, filters={**filters, "status": "Active"}, pluck="name"):
            enqueue_post(mirror)
    except Exception as exc:
        generate_error_log("Gmail thread mirror: could not queue new emails", exception=exc)
