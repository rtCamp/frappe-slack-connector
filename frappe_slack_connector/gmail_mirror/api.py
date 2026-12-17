"""
What the Gmail Thread form calls: the state of a thread's mirror, and start, stop and retry.
``find_thread`` is for a client outside the ERP, which knows a thread only by its Gmail ids.
"""

import frappe
from frappe import _
from frappe.utils import get_fullname
from frappe.utils.file_lock import LockTimeoutError

from frappe_slack_connector.gmail_mirror import LIVE_STATUSES, MIRROR, is_enabled
from frappe_slack_connector.gmail_mirror.job import enqueue_post
from frappe_slack_connector.gmail_mirror.messages import RESUMED_TEXT, STOPPED_TEXT, resumed_blocks, stopped_blocks
from frappe_slack_connector.gmail_mirror.slack import PROBLEM_MESSAGES, channel_problem, mirror_client
from frappe_slack_connector.helpers.error import generate_error_log
from frappe_slack_connector.helpers.locks import job_lock
from frappe_slack_connector.slack.app import CHANNEL_ID_PATTERN, SlackIntegration

START_LOCK_TIMEOUT = 10
# "permalink" is the link to the Slack thread, empty until the job has posted its first message
STATUS_FIELDS = ["name", "status", "channel_name", "last_error", "retry_count", "permalink"]
# A thread's stopped mirrors, the one stopped last first. By "modified", not by "creation":
# a mirror made earlier can be the one stopped last, after the thread went to another
# channel and came back, or after two threads were merged. A stopped mirror's "modified"
# is the time of its Stop: the job and a rename of the thread leave it alone
STOPPED_LAST_FIRST = "modified desc, creation desc, name desc"
# Entries of a list of Message-IDs looked at when finding a thread; a longer list is cut
MAX_MESSAGE_IDS = 200
# Threads read per lookup when finding a thread; the first one the user may read is taken
MAX_MATCHES = 20


def _live_mirror(thread: str, fields: list[str]):
    rows = frappe.get_all(
        MIRROR, filters={"gmail_thread": thread, "status": ["in", LIVE_STATUSES]}, fields=fields, limit=1
    )
    return rows[0] if rows else None


def _locked_mirror(thread: str, statuses: tuple[str, ...], fields: list[str]):
    """
    The thread's mirror in one of the statuses, as it is now, held until this request
    commits. The job writes to the mirror while a request runs, and with snapshot
    isolation the database refuses a write to a row that changed after the transaction
    first read anything. So the request starts a new transaction here, whose first
    statement is a locking read: it sees what the job has committed and makes the job
    wait with what it has not.
    """
    frappe.db.commit()  # nosemgrep
    return frappe.db.get_value(
        MIRROR, {"gmail_thread": thread, "status": ["in", statuses]}, fields, as_dict=True, for_update=True
    )


def _resolve_channel_id(channel: str) -> str | None:
    """The Slack ID for a Slack Channel row; the row's own value when it is an ID, else looked up by name."""
    stored = frappe.db.get_value("Slack Channel", channel, "channel_id")
    if stored and CHANNEL_ID_PATTERN.match(stored):
        return stored
    return SlackIntegration().resolve_channel_id(stored or channel)


def _post_note(mirror, text: str, blocks: list[dict]) -> None:
    """
    A note in the mirror's Slack thread. Best effort: the change it announces has already
    been made. The note names the user, so it is not sent to a channel that can no longer
    take the mirror, such as one that has since been shared with another organisation.
    """
    try:
        client = mirror_client()
        if channel_problem(client, mirror.channel_id):
            return
        client.chat_postMessage(
            channel=mirror.channel_id,
            thread_ts=mirror.thread_ts,
            text=text,
            blocks=blocks,
            unfurl_links=False,
            unfurl_media=False,
        )
    except Exception as exc:
        generate_error_log(
            "Gmail thread mirror: could not post a note in Slack", message=f"Mirror {mirror.name}", exception=exc
        )


def _shown_mirror(thread: str) -> dict | None:
    """The mirror a user is shown for the thread: the live one, else the one stopped last."""
    mirror = _live_mirror(thread, STATUS_FIELDS)
    if not mirror:
        stopped = frappe.get_all(
            MIRROR,
            filters={"gmail_thread": thread, "status": "Stopped"},
            fields=STATUS_FIELDS,
            order_by=STOPPED_LAST_FIRST,
            limit=1,
        )
        mirror = stopped[0] if stopped else None
    return dict(mirror) if mirror else None


@frappe.whitelist()
def get_status(thread: str) -> dict:
    """Whether mirroring is available, and the thread's mirror: the live one, else the last stopped one."""
    if not is_enabled():
        return {"enabled": False, "mirror": None}
    _check(thread, "read")
    return {"enabled": True, "mirror": _shown_mirror(thread)}


def _message_ids(message_ids: str | list | None) -> list[str]:
    """
    Message-IDs as the Gmail Thread app stores them: without the angle brackets of the
    header. Text is read as a JSON list when it is one (how a query string carries a
    list), and as a single id otherwise. Of a list, the first MAX_MESSAGE_IDS entries
    are looked at, and those that are not text are dropped.
    """
    if isinstance(message_ids, str):
        text = message_ids.strip()
        parsed = None
        if text.startswith("["):
            try:
                parsed = frappe.parse_json(text)
            except ValueError:
                parsed = []
        message_ids = parsed if isinstance(parsed, list) else [text]
    cleaned = [
        message_id.strip().strip('"').strip().strip("<>").strip()
        # Cut before anything else: the work done here is bounded by the limit, not by what was sent
        for message_id in (message_ids or [])[:MAX_MESSAGE_IDS]
        if isinstance(message_id, str)
    ]
    return list(dict.fromkeys(message_id for message_id in cleaned if message_id))


def _candidates(thread_id: str, message_ids: list[str]):
    """
    Gmail Threads that may be the thread one mailbox knows by these ids, best match first,
    looked up the way the Gmail Thread app matches on import: by its own thread id, then
    by the ids it noted from other mailboxes and emails, then by the Message-ID stored on
    each email. More than one can match: ids from reply headers are noted on every thread
    that quotes them.
    """
    seen = set()

    def unseen(names):
        for name in names:
            if name and name not in seen:
                seen.add(name)
                yield name

    thread_id = (thread_id or "").strip()
    if thread_id:
        yield from unseen([frappe.db.get_value("Gmail Thread", {"gmail_thread_id": thread_id})])
    ids = [thread_id, *message_ids] if thread_id else message_ids
    if not ids:
        return
    # Each thread once: a long thread matches once per email, and counted in rows it
    # could use up the limit alone, hiding a thread the user may read behind one they may not
    threads = {"pluck": "parent", "distinct": True, "order_by": "parent asc", "limit": MAX_MATCHES}
    in_thread = {"parenttype": "Gmail Thread"}
    yield from unseen(
        frappe.get_all("Gmail Thread Reference", filters={"reference_id": ["in", ids], **in_thread}, **threads)
    )
    if message_ids:
        # Not indexed: this reads the whole email table, which is why it comes last
        yield from unseen(
            frappe.get_all("Single Email CT", filters={"email_message_id": ["in", message_ids], **in_thread}, **threads)
        )


def _allowed(thread: str, ptype: str) -> bool:
    try:
        return bool(frappe.has_permission("Gmail Thread", ptype, doc=thread))
    except frappe.DoesNotExistError:
        # The thread is not there, or the record it is linked to is gone: the Gmail Thread
        # app asks that record. Either way the answer is no, without saying which
        frappe.clear_last_message()
        return False


def _check(thread: str, ptype: str) -> None:
    if not _allowed(thread, ptype):
        frappe.throw(_("You do not have access to this email thread."), frappe.PermissionError)


@frappe.whitelist()
def find_thread(thread_id: str, message_ids: str | list | None = None) -> dict:
    """
    For a client that knows an email thread only by its Gmail ids, such as a Gmail add-on:
    the Gmail Thread holding it, and the mirror its form would show. Gmail's thread ids
    differ per mailbox, so the Message-IDs of the thread's emails are needed to find a
    thread that was imported from someone else's mailbox.

    A thread the user may not read is reported like one that is not there.
    """
    if not is_enabled():
        return {"enabled": False, "thread": None, "mirror": None}
    # Someone who may read no email thread at all gets no lookup
    if frappe.has_permission("Gmail Thread", "read"):
        for name in _candidates(thread_id, _message_ids(message_ids)):
            if _allowed(name, "read"):
                subject = frappe.db.get_value("Gmail Thread", name, "subject_of_first_mail")
                return {"enabled": True, "thread": {"name": name, "subject": subject}, "mirror": _shown_mirror(name)}
    return {"enabled": True, "thread": None, "mirror": None}


@frappe.whitelist(methods=["POST"])
def start(thread: str, channel: str) -> str:
    """
    Mirror the Gmail Thread into the given Slack Channel row; returns the mirror's name.
    A mirror of the same thread that was stopped in the same channel is continued in
    its Slack thread; otherwise a new Slack thread is started.
    """
    if not is_enabled():
        frappe.throw(_("Gmail thread mirroring is not enabled."))
    _check(thread, "write")
    if not frappe.db.exists("Slack Channel", channel):
        frappe.throw(_("Could not find Slack channel {0}.").format(channel))
    frappe.has_permission("Slack Channel", "read", doc=channel, throw=True)

    channel_id = _resolve_channel_id(channel)
    if not channel_id:
        frappe.throw(_("Could not find Slack channel {0}.").format(channel))
    problem = channel_problem(mirror_client(), channel_id)
    if problem:
        frappe.throw(_(PROBLEM_MESSAGES[problem]).format(channel))

    resumed = None
    try:
        # Two clicks at once must not both pass the "already mirrored" check
        with job_lock(f"gmail_mirror_start_{thread}", START_LOCK_TIMEOUT):
            live = _live_mirror(thread, ["channel_name"])
            if live:
                frappe.throw(
                    _("This thread is already mirrored in #{0}. Stop that mirror first.").format(live.channel_name)
                )
            resumed = _resume(thread, channel, channel_id)
            name = resumed.name if resumed else _create(thread, channel, channel_id)
            # Committed while the lock is held: the next request to take it must find this mirror
            frappe.db.commit()  # nosemgrep
    except LockTimeoutError:
        frappe.throw(_("Another request for this thread is in progress. Try again in a moment."))
    if resumed:
        _post_note(resumed, RESUMED_TEXT, resumed_blocks(get_fullname(frappe.session.user)))
    enqueue_post(name)
    return name


def _create(thread: str, channel: str, channel_id: str) -> str:
    mirror = frappe.get_doc(
        {
            "doctype": MIRROR,
            "gmail_thread": thread,
            "channel_id": channel_id,
            "channel_name": channel,
            "status": "Active",
        }
    )
    mirror.insert(ignore_permissions=True)
    return mirror.name


def _resume(thread: str, channel: str, channel_id: str):
    """
    Reactivate the thread's mirror that was stopped last in this channel, if it can
    be continued, and return its row: it has a Slack thread and no recorded error. A
    mirror stopped while failed keeps its error, so Stop then Send again starts afresh
    when a Slack thread is gone.
    """
    rows = frappe.get_all(
        MIRROR,
        filters={"gmail_thread": thread, "channel_id": channel_id, "status": "Stopped"},
        fields=["name", "channel_id", "thread_ts", "last_error"],
        # The same order as the mirror a user is shown: what they see is what is continued
        order_by=STOPPED_LAST_FIRST,
        limit=1,
    )
    if not rows or not rows[0].thread_ts or rows[0].last_error:
        return None
    mirror = rows[0]
    frappe.db.set_value(MIRROR, mirror.name, {"status": "Active", "retry_count": 0, "channel_name": channel})
    return mirror


@frappe.whitelist(methods=["POST"])
def stop(thread: str) -> None:
    """Stop the thread's mirror. Messages already in Slack stay; a note says no more will follow."""
    if not is_enabled():
        frappe.throw(_("Gmail thread mirroring is not enabled."))
    _check(thread, "write")
    mirror = _locked_mirror(thread, LIVE_STATUSES, ["name", "status", "channel_id", "thread_ts"])
    if not mirror:
        frappe.throw(_("This thread is not mirrored."))
    values = {"status": "Stopped"}
    if mirror.status == "Active":
        # A passing error that was still being retried is not a reason to refuse a later resume.
        # The error of a mirror that has failed for good is kept, so that sending again does
        # not resume a Slack thread that is gone
        values.update(retry_count=0, last_error="")
    frappe.db.set_value(MIRROR, mirror.name, values)
    # Committed before Slack is called: a job that is posting only sees a committed Stop
    frappe.db.commit()  # nosemgrep
    if mirror.thread_ts:
        _post_note(mirror, STOPPED_TEXT, stopped_blocks(get_fullname(frappe.session.user)))


@frappe.whitelist(methods=["POST"])
def retry(thread: str) -> None:
    """Run a failed mirror again; it continues in its Slack thread from the first email not yet posted."""
    if not is_enabled():
        frappe.throw(_("Gmail thread mirroring is not enabled."))
    _check(thread, "write")
    # Only a mirror that is Failed now: a Stop committed while this request ran stands, or
    # this mirror could run beside one started in another channel after that Stop
    mirror = _locked_mirror(thread, ("Failed",), ["name"])
    if not mirror:
        frappe.throw(_("There is nothing to retry."))
    frappe.db.set_value(MIRROR, mirror.name, {"status": "Active", "retry_count": 0, "last_error": ""})
    enqueue_post(mirror.name, after_commit=True)
