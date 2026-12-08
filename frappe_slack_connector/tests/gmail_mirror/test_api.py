import contextlib
from unittest.mock import MagicMock, patch

import frappe
from frappe.handler import execute_cmd
from frappe.tests import IntegrationTestCase
from frappe.utils.file_lock import LockTimeoutError

from frappe_slack_connector.gmail_mirror import MIRROR
from frappe_slack_connector.gmail_mirror.api import (
    MAX_MATCHES,
    MAX_MESSAGE_IDS,
    find_thread,
    get_status,
    retry,
    start,
    stop,
)
from frappe_slack_connector.tests import (
    TEST_SLACK_CHANNEL_ID,
    TEST_USER,
    TEST_USER_2,
    as_user,
    build_slack_client_mock,
    make_test_slack_channel,
    make_test_user,
)
from frappe_slack_connector.tests.gmail_mirror import (
    add_test_email,
    api_error,
    channel_info,
    make_test_mirror,
    make_test_thread,
    requires_gmail_thread,
    set_mirroring,
)

API = "frappe_slack_connector.gmail_mirror.api"
CHANNEL = "test-fsc"
# A role that may read Slack Channel rows
CHANNEL_ROLE = "Projects User"
# What find_thread answers for a thread that is not there, or that the user may not read
NOT_FOUND = {"enabled": True, "thread": None, "mirror": None}


@contextlib.contextmanager
def _no_lock(name, timeout):
    yield


class _ApiTestCase(IntegrationTestCase):
    """Slack is a mock, the job is not queued, and the lock (which commits) is held back."""

    def setUp(self):
        super().setUp()
        set_mirroring(True)
        make_test_slack_channel(channel_name=CHANNEL)
        self.client = build_slack_client_mock()
        for name, replacement in (
            ("mirror_client", {"return_value": self.client}),
            ("enqueue_post", {}),
            ("job_lock", {"new": _no_lock}),
            ("generate_error_log", {}),
            ("frappe.db.commit", {}),
        ):
            patcher = patch(f"{API}.{name}", **replacement)
            setattr(self, name.rsplit(".", 1)[-1], patcher.start())
            self.addCleanup(patcher.stop)

    def mirrors_of(self, thread):
        return frappe.db.count(MIRROR, {"gmail_thread": thread.name})

    def job_commits_meanwhile(self, mirror, values: dict) -> None:
        """
        The job changes the mirror while a request runs. The request's transaction cannot
        see that until it commits and a new one begins, so the change lands at its next commit.
        """

        def commit():
            self.commit.side_effect = None
            frappe.db.set_value(MIRROR, mirror.name, values)

        self.commit.side_effect = commit


@requires_gmail_thread
class TestStart(_ApiTestCase):
    def test_creates_one_active_mirror_and_queues_the_job(self):
        thread = make_test_thread("fsc-api-start")
        name = start(thread.name, CHANNEL)
        row = frappe.db.get_value(MIRROR, name, ["gmail_thread", "channel_id", "channel_name", "status"], as_dict=True)
        self.assertEqual(
            (row.gmail_thread, row.channel_id, row.channel_name, row.status),
            (thread.name, TEST_SLACK_CHANNEL_ID, CHANNEL, "Active"),
        )
        self.enqueue_post.assert_called_once_with(name)
        self.client.chat_postMessage.assert_not_called()

    def test_second_start_is_refused(self):
        thread = make_test_thread("fsc-api-twice")
        start(thread.name, CHANNEL)
        with self.assertRaisesRegex(
            frappe.ValidationError, r"^This thread is already mirrored in #test-fsc\. Stop that mirror first\.$"
        ):
            start(thread.name, CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 1)

    def test_the_new_mirror_is_committed_before_the_lock_is_released(self):
        """A second request that takes the lock next must find this mirror, or two Slack threads would start."""
        thread = make_test_thread("fsc-api-lock")
        order = []

        @contextlib.contextmanager
        def lock(name, timeout):
            order.append(f"acquire {name}")
            yield
            order.append("release")

        self.commit.side_effect = lambda: order.append("commit")
        self.enqueue_post.side_effect = lambda *args, **kwargs: order.append("enqueue")
        with patch(f"{API}.job_lock", lock):
            start(thread.name, CHANNEL)
        self.assertEqual(order, [f"acquire gmail_mirror_start_{thread.name}", "commit", "release", "enqueue"])

    def test_start_while_another_start_holds_the_lock_is_refused(self):
        thread = make_test_thread("fsc-api-busy")
        with (
            patch(f"{API}.job_lock", side_effect=LockTimeoutError),
            self.assertRaisesRegex(
                frappe.ValidationError,
                r"^Another request for this thread is in progress\. Try again in a moment\.$",
            ),
        ):
            start(thread.name, CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 0)
        self.enqueue_post.assert_not_called()

    def test_refused_while_a_failed_mirror_exists(self):
        """A failed mirror is retried or stopped, never bypassed: a failure must not lead to a second Slack thread."""
        thread = make_test_thread("fsc-api-failed")
        make_test_mirror(thread.name, status="Failed")
        with self.assertRaisesRegex(frappe.ValidationError, "already mirrored"):
            start(thread.name, CHANNEL)

    def test_refusals_from_the_channel(self):
        thread = make_test_thread("fsc-api-channel")
        cases = (
            ({"is_member": False}, "Invite the Slack bot to #test-fsc first"),
            ({"is_ext_shared": True}, "shared with another organisation"),
            ({"is_archived": True}, "is archived"),
        )
        for flags, text in cases:
            with self.subTest(flags=flags):
                self.client.conversations_info.return_value = channel_info(**flags)
                with self.assertRaisesRegex(frappe.ValidationError, text):
                    start(thread.name, CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 0)
        self.enqueue_post.assert_not_called()

    def test_channel_row_holding_a_name_is_resolved_or_refused(self):
        """Some Slack Channel rows hold a name where the ID should be; a name is never stored as the channel ID."""
        thread = make_test_thread("fsc-api-named")
        make_test_slack_channel(channel_id="fsc-old-name", channel_name="fsc-named-only")
        with patch(f"{API}.SlackIntegration") as integration:
            integration.return_value.resolve_channel_id.return_value = "C0REAL0001"
            name = start(thread.name, "fsc-named-only")
            # the name the row holds is looked up, not the row's own name
            integration.return_value.resolve_channel_id.assert_called_once_with("fsc-old-name")
            self.assertEqual(frappe.db.get_value(MIRROR, name, "channel_id"), "C0REAL0001")
            stop(thread.name)
            integration.return_value.resolve_channel_id.return_value = None
            with self.assertRaisesRegex(frappe.ValidationError, r"^Could not find Slack channel fsc-named-only\.$"):
                start(thread.name, "fsc-named-only")

    def test_unknown_channel_row_is_refused(self):
        thread = make_test_thread("fsc-api-nochannel")
        with self.assertRaisesRegex(frappe.ValidationError, r"^Could not find Slack channel fsc-no-such-row\.$"):
            start(thread.name, "fsc-no-such-row")

    def test_needs_write_access_to_the_thread(self):
        thread = make_test_thread("fsc-api-perm")
        make_test_user(TEST_USER)
        with as_user(TEST_USER), self.assertRaises(frappe.PermissionError):
            start(thread.name, CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 0)

    def test_needs_read_access_to_the_channel_row(self):
        user = make_test_user(TEST_USER)
        user.add_roles("Desk User")
        thread = make_test_thread("fsc-api-chanperm", involved_users=[{"account": TEST_USER}])
        with as_user(TEST_USER):
            self.assertTrue(frappe.has_permission("Gmail Thread", "write", doc=thread.name))
            with self.assertRaises(frappe.PermissionError):
                start(thread.name, CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 0)

    def test_refused_when_the_feature_is_off(self):
        thread = make_test_thread("fsc-api-off")
        set_mirroring(False)
        with self.assertRaisesRegex(frappe.ValidationError, r"^Gmail thread mirroring is not enabled\.$"):
            start(thread.name, CHANNEL)


@requires_gmail_thread
class TestSendAgain(_ApiTestCase):
    def test_same_channel_resumes_the_stopped_mirror(self):
        thread = make_test_thread("fsc-api-resume")
        mirror = make_test_mirror(thread.name, status="Stopped", thread_ts="7.1")
        self.assertEqual(start(thread.name, CHANNEL), mirror.name)
        row = frappe.db.get_value(MIRROR, mirror.name, ["status", "thread_ts", "retry_count"], as_dict=True)
        self.assertEqual((row.status, row.thread_ts, row.retry_count), ("Active", "7.1", 0))
        self.assertEqual(self.mirrors_of(thread), 1)
        # one note, in the old Slack thread
        self.client.chat_postMessage.assert_called_once()
        note = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((note["channel"], note["thread_ts"]), (TEST_SLACK_CHANNEL_ID, "7.1"))
        self.assertIn("resumed", note["text"])
        self.enqueue_post.assert_called_once_with(mirror.name)

    def test_resume_survives_a_failed_note(self):
        thread = make_test_thread("fsc-api-resume-note")
        mirror = make_test_mirror(thread.name, status="Stopped", thread_ts="7.1")
        self.client.chat_postMessage.side_effect = api_error("internal_error")
        self.assertEqual(start(thread.name, CHANNEL), mirror.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, "status"), "Active")
        self.generate_error_log.assert_called_once()

    def test_another_channel_gets_a_second_mirror(self):
        thread = make_test_thread("fsc-api-other")
        first = make_test_mirror(thread.name, status="Stopped", thread_ts="7.1")
        make_test_slack_channel(channel_id="C0FSC0009", channel_name="other-fsc")
        second = start(thread.name, "other-fsc")
        self.assertNotEqual(first.name, second)
        self.assertEqual(frappe.db.get_value(MIRROR, second, ["channel_id", "thread_ts"]), ("C0FSC0009", None))
        self.assertEqual(frappe.db.get_value(MIRROR, first.name, "status"), "Stopped")
        self.client.chat_postMessage.assert_not_called()

    def test_mirror_stopped_while_failed_is_not_resumed(self):
        """Stop then Send again is the way out of a Slack thread that is gone."""
        thread = make_test_thread("fsc-api-dead")
        make_test_mirror(thread.name, status="Stopped", thread_ts="7.1", last_error="Slack error: thread_not_found")
        name = start(thread.name, CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 2)
        self.assertIsNone(frappe.db.get_value(MIRROR, name, "thread_ts"))

    def test_mirror_stopped_before_its_parent_was_posted_is_not_resumed(self):
        thread = make_test_thread("fsc-api-noparent")
        first = start(thread.name, CHANNEL)
        stop(thread.name)
        second = start(thread.name, CHANNEL)
        self.assertNotEqual(first, second)
        self.assertEqual(frappe.db.get_value(MIRROR, first, "status"), "Stopped")


@requires_gmail_thread
class TestStopAndRetry(_ApiTestCase):
    def test_stop_posts_one_note_in_the_slack_thread(self):
        thread = make_test_thread("fsc-api-stop")
        mirror = make_test_mirror(thread.name, thread_ts="5.1")
        stop(thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, "status"), "Stopped")
        self.client.chat_postMessage.assert_called_once()
        note = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual((note["channel"], note["thread_ts"]), (TEST_SLACK_CHANNEL_ID, "5.1"))
        self.assertIn("stopped", note["text"])

    def test_stop_is_committed_before_the_note_is_posted(self):
        """The running job only sees a committed Stop; a slow Slack call must not let it keep posting."""
        thread = make_test_thread("fsc-api-stop-order")
        make_test_mirror(thread.name, thread_ts="5.1")
        order = []
        self.commit.side_effect = lambda: order.append("commit")
        self.client.chat_postMessage.side_effect = lambda **kwargs: order.append("note") or {"ok": True, "ts": "5.2"}
        stop(thread.name)
        self.assertEqual(order, ["commit", "commit", "note"])

    def test_stop_with_a_pending_temporary_error_can_still_be_resumed(self):
        """Only a mirror stopped while failed keeps its error; a passing error must not cost the Slack thread."""
        thread = make_test_thread("fsc-api-stop-pending")
        mirror = make_test_mirror(thread.name, thread_ts="5.1", retry_count=2, last_error="Slack error: internal_error")
        stop(thread.name)
        row = frappe.db.get_value(MIRROR, mirror.name, ["status", "retry_count", "last_error"], as_dict=True)
        self.assertEqual((row.status, row.retry_count, row.last_error or ""), ("Stopped", 0, ""))
        self.assertEqual(start(thread.name, CHANNEL), mirror.name)

    def test_stop_survives_a_slack_failure(self):
        thread = make_test_thread("fsc-api-stop-fail")
        mirror = make_test_mirror(thread.name, thread_ts="5.1")
        self.client.chat_postMessage.side_effect = api_error("internal_error")
        stop(thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, "status"), "Stopped")
        self.generate_error_log.assert_called_once()

    def test_stop_before_the_parent_was_posted_posts_nothing(self):
        thread = make_test_thread("fsc-api-stop-early")
        make_test_mirror(thread.name)
        stop(thread.name)
        self.client.chat_postMessage.assert_not_called()

    def test_stop_works_on_a_failed_mirror_and_keeps_its_error(self):
        thread = make_test_thread("fsc-api-stop-failed")
        mirror = make_test_mirror(thread.name, status="Failed", last_error="boom", thread_ts="5.1")
        stop(thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, ["status", "last_error"]), ("Stopped", "boom"))

    def test_stop_keeps_the_error_of_a_mirror_that_failed_while_the_request_ran(self):
        """Failed for good by the job meanwhile: wiping the error would let Send again resume a dead Slack thread."""
        thread = make_test_thread("fsc-api-stop-race")
        mirror = make_test_mirror(thread.name, thread_ts="5.5")
        self.job_commits_meanwhile(mirror, {"status": "Failed", "last_error": "Slack error: thread_not_found"})
        stop(thread.name)
        row = frappe.db.get_value(MIRROR, mirror.name, ["status", "last_error"], as_dict=True)
        self.assertEqual((row.status, row.last_error), ("Stopped", "Slack error: thread_not_found"))
        # and so it is not resumed: a new mirror, a new Slack thread
        self.assertNotEqual(start(thread.name, CHANNEL), mirror.name)

    def test_stop_clears_a_passing_error_the_job_noted_while_the_request_ran(self):
        thread = make_test_thread("fsc-api-stop-race-passing")
        mirror = make_test_mirror(thread.name, thread_ts="5.6")
        self.job_commits_meanwhile(mirror, {"retry_count": 1, "last_error": "Slack error: internal_error"})
        stop(thread.name)
        row = frappe.db.get_value(MIRROR, mirror.name, ["status", "retry_count", "last_error"], as_dict=True)
        self.assertEqual((row.status, row.retry_count, row.last_error or ""), ("Stopped", 0, ""))
        self.assertEqual(start(thread.name, CHANNEL), mirror.name)

    def test_stop_posts_no_note_in_a_channel_that_can_no_longer_take_the_mirror(self):
        """The note names the user. A mirror fails when its channel is shared with another organisation, and
        stopping that mirror must not send a name there."""
        thread = make_test_thread("fsc-api-stop-shared")
        cases = ({"is_ext_shared": True}, {"is_pending_ext_shared": True}, {"is_archived": True}, {"is_member": False})
        for flags in cases:
            with self.subTest(flags=flags):
                mirror = make_test_mirror(thread.name, status="Failed", last_error="boom", thread_ts="5.1")
                self.client.conversations_info.return_value = channel_info(**flags)
                stop(thread.name)
                self.client.conversations_info.assert_called_with(channel=TEST_SLACK_CHANNEL_ID)
                self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, "status"), "Stopped")
        self.client.chat_postMessage.assert_not_called()
        self.generate_error_log.assert_not_called()

    def test_stop_survives_a_channel_that_cannot_be_checked(self):
        thread = make_test_thread("fsc-api-stop-unchecked")
        mirror = make_test_mirror(thread.name, thread_ts="5.1")
        self.client.conversations_info.side_effect = api_error("internal_error")
        stop(thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, "status"), "Stopped")
        self.client.chat_postMessage.assert_not_called()
        self.generate_error_log.assert_called_once()

    def test_stop_is_refused_when_the_feature_is_off(self):
        """Like Start and Retry: while mirroring is switched off, nothing is sent to Slack."""
        thread = make_test_thread("fsc-api-stop-off")
        mirror = make_test_mirror(thread.name, thread_ts="5.1")
        set_mirroring(False)
        with self.assertRaisesRegex(frappe.ValidationError, r"^Gmail thread mirroring is not enabled\.$"):
            stop(thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, "status"), "Active")
        self.client.chat_postMessage.assert_not_called()

    def test_stop_without_a_mirror_is_refused(self):
        thread = make_test_thread("fsc-api-stop-none")
        with self.assertRaisesRegex(frappe.ValidationError, r"^This thread is not mirrored\.$"):
            stop(thread.name)

    def test_stop_needs_write_access_to_the_thread(self):
        thread = make_test_thread("fsc-api-stop-perm")
        mirror = make_test_mirror(thread.name)
        make_test_user(TEST_USER)
        with as_user(TEST_USER), self.assertRaises(frappe.PermissionError):
            stop(thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, "status"), "Active")

    def test_retry_reactivates_a_failed_mirror_in_place(self):
        thread = make_test_thread("fsc-api-retry")
        mirror = make_test_mirror(thread.name, status="Failed", retry_count=5, last_error="x", thread_ts="6.1")
        retry(thread.name)
        row = frappe.db.get_value(
            MIRROR, mirror.name, ["status", "retry_count", "last_error", "thread_ts"], as_dict=True
        )
        self.assertEqual((row.status, row.retry_count, row.last_error or "", row.thread_ts), ("Active", 0, "", "6.1"))
        self.enqueue_post.assert_called_once_with(mirror.name, after_commit=True)
        self.assertEqual(self.mirrors_of(thread), 1)

    def test_retry_leaves_a_mirror_that_was_stopped_while_the_request_ran(self):
        """A Stop committed meanwhile stands; reactivating would put this mirror beside one started
        in another channel after the Stop."""
        thread = make_test_thread("fsc-api-retry-race")
        mirror = make_test_mirror(thread.name, status="Failed", last_error="x", thread_ts="6.2")
        self.job_commits_meanwhile(mirror, {"status": "Stopped"})
        with self.assertRaisesRegex(frappe.ValidationError, r"^There is nothing to retry\.$"):
            retry(thread.name)
        row = frappe.db.get_value(MIRROR, mirror.name, ["status", "last_error"], as_dict=True)
        self.assertEqual((row.status, row.last_error), ("Stopped", "x"))
        self.enqueue_post.assert_not_called()

    def test_retry_is_refused_when_the_feature_is_off(self):
        thread = make_test_thread("fsc-api-retry-off")
        mirror = make_test_mirror(thread.name, status="Failed", last_error="x")
        set_mirroring(False)
        with self.assertRaisesRegex(frappe.ValidationError, r"^Gmail thread mirroring is not enabled\.$"):
            retry(thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, mirror.name, ["status", "last_error"]), ("Failed", "x"))
        self.enqueue_post.assert_not_called()

    def test_retry_on_an_active_mirror_is_refused(self):
        thread = make_test_thread("fsc-api-retry-active")
        make_test_mirror(thread.name)
        with self.assertRaisesRegex(frappe.ValidationError, r"^There is nothing to retry\.$"):
            retry(thread.name)
        self.enqueue_post.assert_not_called()


@requires_gmail_thread
class TestGetStatus(_ApiTestCase):
    def test_reports_the_live_mirror_then_the_last_stopped_one(self):
        thread = make_test_thread("fsc-api-status")
        self.assertEqual(get_status(thread.name), {"enabled": True, "mirror": None})
        stopped = make_test_mirror(thread.name, status="Stopped")
        self.assertEqual(get_status(thread.name)["mirror"]["name"], stopped.name)
        failed = make_test_mirror(thread.name, status="Failed", last_error="boom", retry_count=5)
        self.assertEqual(
            get_status(thread.name)["mirror"],
            {
                "name": failed.name,
                "status": "Failed",
                "channel_name": CHANNEL,
                "last_error": "boom",
                "retry_count": 5,
                "permalink": None,
            },
        )

    def test_reports_the_link_to_the_slack_thread_once_the_job_has_noted_it(self):
        thread = make_test_thread("fsc-api-status-link")
        link = "https://example.slack.com/archives/C0TEST/p1700000000000001"
        make_test_mirror(thread.name, thread_ts="1700000000.000001", permalink=link)
        self.assertEqual(get_status(thread.name)["mirror"]["permalink"], link)
        self.assertEqual(find_thread("fsc-api-status-link")["mirror"]["permalink"], link)

    def test_feature_off_reports_nothing(self):
        thread = make_test_thread("fsc-api-status-off")
        make_test_mirror(thread.name)
        set_mirroring(False)
        self.assertEqual(get_status(thread.name), {"enabled": False, "mirror": None})

    def test_needs_read_access_to_the_thread(self):
        thread = make_test_thread("fsc-api-status-perm")
        make_test_user(TEST_USER)
        with as_user(TEST_USER), self.assertRaises(frappe.PermissionError):
            get_status(thread.name)


@requires_gmail_thread
class TestFindThread(_ApiTestCase):
    """What a client outside the ERP, such as a Gmail add-on, asks: it knows a thread only by its Gmail ids."""

    def test_finds_the_thread_by_its_gmail_thread_id(self):
        thread = make_test_thread("fsc-find-own")
        self.assertEqual(
            find_thread("fsc-find-own"),
            {"enabled": True, "thread": {"name": thread.name, "subject": "Quarterly plan"}, "mirror": None},
        )

    def test_reports_the_mirror_the_form_would_show(self):
        thread = make_test_thread("fsc-find-mirror")
        failed = make_test_mirror(thread.name, status="Failed", last_error="boom", retry_count=5)
        self.assertEqual(find_thread("fsc-find-mirror")["mirror"], get_status(thread.name)["mirror"])
        self.assertEqual(find_thread("fsc-find-mirror")["mirror"]["name"], failed.name)

    def test_finds_a_thread_imported_from_another_mailbox_by_its_thread_id_there(self):
        """Gmail's thread ids differ per mailbox; the Gmail app notes the other mailboxes' ids as references."""
        thread = make_test_thread(
            "fsc-find-ref", references=[{"reference_id": "fsc-find-ref-other", "reference_type": "Thread-ID"}]
        )
        self.assertEqual(find_thread("fsc-find-ref-other")["thread"]["name"], thread.name)

    def test_finds_a_thread_by_the_message_id_of_one_of_its_emails(self):
        thread = make_test_thread("fsc-find-msg", emails=0)
        add_test_email(thread, 1, email_message_id="fsc-find-1@mail.example.com")
        add_test_email(thread, 2, email_message_id="Xfsc-find-2@mail.example.comX")
        for message_ids in (
            ["unknown@mail.example.com", "fsc-find-1@mail.example.com"],
            ["<Xfsc-find-2@mail.example.comX>"],  # nothing but the angle brackets is taken off
            ["<fsc-find-1@mail.example.com>"],  # as the header carries it
            '["<fsc-find-1@mail.example.com>"]',  # as a query string carries a list
        ):
            with self.subTest(message_ids=message_ids):
                self.assertEqual(find_thread("fsc-find-msg-other", message_ids)["thread"]["name"], thread.name)

    def test_finds_a_thread_by_a_message_id_noted_as_a_reference(self):
        thread = make_test_thread(
            "fsc-find-msgref",
            references=[{"reference_id": "fsc-find-9@mail.example.com", "reference_type": "Message-ID"}],
        )
        found = find_thread("fsc-find-msgref-other", ["<fsc-find-9@mail.example.com>"])
        self.assertEqual(found["thread"]["name"], thread.name)

    def test_only_the_first_message_ids_are_looked_at(self):
        thread = make_test_thread("fsc-find-cap", emails=0)
        add_test_email(thread, 1, email_message_id="fsc-cap@mail.example.com")
        filler = [f"filler-{n}@mail.example.com" for n in range(MAX_MESSAGE_IDS)]
        last_looked_at = find_thread("fsc-find-cap-other", [*filler[:-1], "fsc-cap@mail.example.com"])
        self.assertEqual(last_looked_at["thread"]["name"], thread.name)
        self.assertEqual(find_thread("fsc-find-cap-other", [*filler, "fsc-cap@mail.example.com"]), NOT_FOUND)
        # the cut is made on what was sent: entries that repeat or are dropped count too
        for entries in (["filler@mail.example.com"] * MAX_MESSAGE_IDS, [None] * MAX_MESSAGE_IDS):
            with self.subTest(entries=entries[0]):
                self.assertEqual(find_thread("fsc-find-cap-other", [*entries, "fsc-cap@mail.example.com"]), NOT_FOUND)

    def test_message_ids_in_other_shapes_than_a_list(self):
        thread = make_test_thread("fsc-find-shapes", emails=0)
        add_test_email(thread, 1, email_message_id="fsc-shape-1@mail.example.com")
        for message_ids in (
            "<fsc-shape-1@mail.example.com>",  # one bare id, as a query string would carry a single one
            '"<fsc-shape-1@mail.example.com>"',  # the same, as JSON text
            ' ["fsc-shape-1@mail.example.com"] ',
        ):
            with self.subTest(message_ids=message_ids):
                self.assertEqual(find_thread("fsc-find-shapes-other", message_ids)["thread"]["name"], thread.name)
        for message_ids in ("[not json", "5", "{}", '[["nested@mail.example.com"]]', "[5, null]"):
            with self.subTest(message_ids=message_ids):
                self.assertEqual(find_thread("fsc-find-shapes-other", message_ids), NOT_FOUND)

    def test_empty_thread_id_matches_nothing_by_itself(self):
        make_test_thread("fsc-find-empty-id", references=[{"reference_id": "x", "reference_type": "Thread-ID"}])
        self.assertEqual(find_thread(""), NOT_FOUND)
        self.assertEqual(find_thread("  ", []), NOT_FOUND)

    def test_unknown_thread_is_reported_as_not_found(self):
        make_test_thread("fsc-find-some")
        for message_ids in (None, [], "", ["nobody@mail.example.com"], [""], ["<>"]):
            with self.subTest(message_ids=message_ids):
                self.assertEqual(find_thread("fsc-find-nothing", message_ids), NOT_FOUND)

    def test_thread_the_user_may_not_read_is_reported_as_not_found(self):
        """No error either: the answer must not tell a user that a thread they cannot read exists."""
        thread = make_test_thread("fsc-find-perm")
        make_test_mirror(thread.name)
        make_test_user(TEST_USER)
        with as_user(TEST_USER):
            self.assertEqual(find_thread("fsc-find-perm"), NOT_FOUND)

    def test_thread_linked_to_a_record_that_is_gone_is_reported_as_not_found(self):
        """The Gmail Thread app asks the linked record for permission; a missing one must not become an error here."""
        thread = make_test_thread("fsc-find-dangling")
        frappe.db.set_value(
            "Gmail Thread", thread.name, {"reference_doctype": "ToDo", "reference_name": "fsc-no-such-todo"}
        )
        make_test_user(TEST_USER)
        frappe.clear_messages()
        with as_user(TEST_USER):
            self.assertEqual(find_thread("fsc-find-dangling"), NOT_FOUND)
        # nor a "not found" message for the client to show
        self.assertEqual(frappe.get_message_log(), [])

    def test_looking_a_thread_up_changes_nothing(self):
        thread = make_test_thread("fsc-find-readonly")
        add_test_email(thread, 3, email_message_id="fsc-find-ro@mail.example.com")
        mirror = make_test_mirror(thread.name, status="Stopped", thread_ts="7.1")
        before = (
            frappe.db.get_value("Gmail Thread", thread.name, "modified"),
            frappe.db.get_value(MIRROR, mirror.name, ["status", "modified", "thread_ts"]),
            frappe.db.count(MIRROR),
        )
        find_thread("fsc-find-readonly")
        find_thread("fsc-find-elsewhere", ["<fsc-find-ro@mail.example.com>"])
        after = (
            frappe.db.get_value("Gmail Thread", thread.name, "modified"),
            frappe.db.get_value(MIRROR, mirror.name, ["status", "modified", "thread_ts"]),
            frappe.db.count(MIRROR),
        )
        self.assertEqual(after, before)
        self.enqueue_post.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_a_client_can_run_the_whole_flow_from_gmail_ids_alone(self):
        """Find by a colleague's ids, start, stop, send again: each step is read back through find_thread."""
        thread = make_test_thread("fsc-find-flow", emails=0)
        add_test_email(thread, 1, email_message_id="fsc-flow-1@mail.example.com")
        ids = ("fsc-flow-in-my-mailbox", ["<fsc-flow-1@mail.example.com>"])

        found = find_thread(*ids)
        self.assertEqual((found["thread"]["name"], found["mirror"]), (thread.name, None))

        name = start(found["thread"]["name"], CHANNEL)
        mirror = find_thread(*ids)["mirror"]
        self.assertEqual((mirror["name"], mirror["status"], mirror["channel_name"]), (name, "Active", CHANNEL))
        self.assertEqual(
            frappe.db.get_value(MIRROR, name, ["gmail_thread", "channel_id", "status"]),
            (thread.name, TEST_SLACK_CHANNEL_ID, "Active"),
        )

        frappe.db.set_value(MIRROR, name, "thread_ts", "8.1")  # the job has posted the parent message
        stop(found["thread"]["name"])
        self.assertEqual(find_thread(*ids)["mirror"]["status"], "Stopped")
        self.assertEqual(frappe.db.get_value(MIRROR, name, "status"), "Stopped")

        self.assertEqual(start(found["thread"]["name"], CHANNEL), name)  # the same mirror is continued
        self.assertEqual(find_thread(*ids)["mirror"], get_status(thread.name)["mirror"])
        self.assertEqual(frappe.db.get_value(MIRROR, name, "status"), "Active")
        self.assertEqual(self.mirrors_of(thread), 1)

    def test_failed_mirror_found_by_gmail_ids_can_be_retried(self):
        thread = make_test_thread("fsc-find-retry")
        failed = make_test_mirror(thread.name, status="Failed", last_error="boom", retry_count=5, thread_ts="9.9")
        found = find_thread("fsc-find-retry")
        self.assertEqual((found["mirror"]["status"], found["mirror"]["last_error"]), ("Failed", "boom"))
        retry(found["thread"]["name"])
        mirror = find_thread("fsc-find-retry")["mirror"]
        self.assertEqual(
            (mirror["name"], mirror["status"], mirror["last_error"] or "", mirror["retry_count"]),
            (failed.name, "Active", "", 0),
        )

    def test_match_the_user_may_not_read_does_not_hide_one_they_may(self):
        """Message-IDs from reply headers can sit in two Gmail Threads, and thread ids can collide across mailboxes."""
        make_test_user(TEST_USER)
        hidden = make_test_thread(
            "fsc-find-two-hidden",
            references=[{"reference_id": "fsc-two@mail.example.com", "reference_type": "Message-ID"}],
        )
        mine = make_test_thread(
            "fsc-find-two-mine",
            involved_users=[{"account": TEST_USER}],
            references=[{"reference_id": "fsc-two@mail.example.com", "reference_type": "Message-ID"}],
        )
        with as_user(TEST_USER):
            # by a reference both hold, whichever row the database returns first
            self.assertEqual(
                find_thread("fsc-find-two-other", ["<fsc-two@mail.example.com>"])["thread"]["name"], mine.name
            )
            # the thread id matches the hidden one; the Message-ID still leads to the readable one
            found = find_thread(hidden.name, ["<fsc-two@mail.example.com>"])
            self.assertEqual(found["thread"]["name"], mine.name)
            self.assertEqual(find_thread(hidden.name), NOT_FOUND)
        self.assertEqual(find_thread(hidden.name)["thread"]["name"], hidden.name)  # Administrator: the id match wins

    def _thread_holding(self, name: str, message_ids: list[str], by: str, **fields):
        """A Gmail Thread that matches each of the Message-IDs: by a reference it noted, or by an email of its own."""
        if by == "references":
            noted = [{"reference_id": message_id, "reference_type": "Message-ID"} for message_id in message_ids]
            return make_test_thread(name, emails=0, references=noted, **fields)
        thread = make_test_thread(name, emails=0, **fields)
        for n, message_id in enumerate(message_ids, start=1):
            add_test_email(thread, n, email_message_id=message_id)
        return thread

    def test_thread_with_many_matches_does_not_crowd_out_one_the_user_may_read(self):
        """A long thread matches once per email. The matches read per lookup are counted in threads, not in rows:
        counted in rows, one thread the user may not read could use them all up."""
        make_test_user(TEST_USER)
        for by in ("references", "emails"):
            with self.subTest(by=by):
                message_ids = [f"fsc-crowd-{by}-{n}@mail.example.com" for n in range(MAX_MATCHES + 1)]
                # a hidden thread on either side of the readable one, whichever way the rows come back
                self._thread_holding(f"fsc-crowd-{by}-1", message_ids[1:], by)
                mine = self._thread_holding(
                    f"fsc-crowd-{by}-2", message_ids[:1], by, involved_users=[{"account": TEST_USER}]
                )
                self._thread_holding(f"fsc-crowd-{by}-3", message_ids[1:], by)
                with as_user(TEST_USER):
                    found = find_thread(f"fsc-crowd-{by}-other", message_ids)["thread"]
                self.assertEqual(found and found["name"], mine.name)

    def test_someone_who_may_read_no_email_thread_at_all_triggers_no_lookup(self):
        """The last lookup reads the whole email table; a portal user has no business causing that."""
        make_test_thread("fsc-find-portal")
        make_test_user(TEST_USER_2, user_type="Website User")
        with as_user(TEST_USER_2), patch(f"{API}._candidates") as candidates:
            self.assertEqual(find_thread("fsc-find-portal", ["x@mail.example.com"]), NOT_FOUND)
        candidates.assert_not_called()

    def test_feature_off_reports_nothing(self):
        make_test_thread("fsc-find-off")
        set_mirroring(False)
        self.assertEqual(find_thread("fsc-find-off"), {"enabled": False, "thread": None, "mirror": None})


@requires_gmail_thread
class TestAsAnOrdinaryUser(_ApiTestCase):
    """
    The tests above run as Administrator, who passes every permission check. Here the
    caller is a desk user who may see the Slack channel, and who either takes part in
    the email thread or does not.
    """

    def setUp(self):
        super().setUp()
        make_test_user(TEST_USER).add_roles("Desk User", CHANNEL_ROLE)

    def _row(self, name):
        return frappe.db.get_value(MIRROR, name, ["gmail_thread", "channel_id", "status", "owner"], as_dict=True)

    def test_participant_can_find_start_stop_and_retry(self):
        thread = make_test_thread("fsc-user-flow", involved_users=[{"account": TEST_USER}])
        with as_user(TEST_USER):
            self.assertEqual(get_status(thread.name), {"enabled": True, "mirror": None})
            self.assertEqual(find_thread("fsc-user-flow")["thread"]["name"], thread.name)
            name = start(thread.name, CHANNEL)
        row = self._row(name)
        self.assertEqual(
            (row.gmail_thread, row.channel_id, row.status, row.owner),
            (thread.name, TEST_SLACK_CHANNEL_ID, "Active", TEST_USER),
        )
        self.enqueue_post.assert_called_once_with(name)

        with as_user(TEST_USER):
            stop(thread.name)
        self.assertEqual(self._row(name).status, "Stopped")

        frappe.db.set_value(MIRROR, name, {"status": "Failed", "last_error": "boom"})
        with as_user(TEST_USER):
            retry(thread.name)
            self.assertEqual(find_thread("fsc-user-flow")["mirror"]["status"], "Active")
            self.assertEqual(get_status(thread.name)["mirror"]["name"], name)
        self.assertEqual(self._row(name).status, "Active")
        self.assertEqual(self.mirrors_of(thread), 1)

    def test_user_outside_the_thread_can_see_and_change_nothing(self):
        thread = make_test_thread("fsc-user-outside")
        failed = make_test_mirror(thread.name, status="Failed", last_error="boom", retry_count=5)
        with as_user(TEST_USER):
            for call in (get_status, stop, retry):
                with self.subTest(call=call.__name__), self.assertRaises(frappe.PermissionError):
                    call(thread.name)
            self.assertEqual(find_thread("fsc-user-outside"), NOT_FOUND)
        row = frappe.db.get_value(MIRROR, failed.name, ["status", "last_error", "retry_count"])
        self.assertEqual(row, ("Failed", "boom", 5))
        self.enqueue_post.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_refusal_does_not_tell_a_missing_thread_from_a_forbidden_one(self):
        """Nor does it name the record a thread is linked to when that record is gone."""
        dangling = make_test_thread("fsc-user-dangling")
        frappe.db.set_value(
            "Gmail Thread", dangling.name, {"reference_doctype": "ToDo", "reference_name": "fsc-gone-todo"}
        )
        make_test_mirror(dangling.name, status="Failed", last_error="boom")
        frappe.clear_messages()
        with as_user(TEST_USER):
            for thread in (dangling.name, "fsc-user-no-such-thread"):
                for call in (get_status, stop, retry, lambda name: start(name, CHANNEL)):
                    with self.subTest(thread=thread, call=getattr(call, "__name__", "start")):
                        with self.assertRaises(frappe.PermissionError) as refused:
                            call(thread)
                        self.assertEqual(str(refused.exception), "You do not have access to this email thread.")
        self.assertNotIn("fsc-gone-todo", str(frappe.get_message_log()))
        self.enqueue_post.assert_not_called()

    def test_user_outside_the_thread_cannot_start_a_mirror(self):
        """The user may see the channel, so nothing but the thread's own permission stands in the way."""
        thread = make_test_thread("fsc-user-outside-start")
        with as_user(TEST_USER), self.assertRaises(frappe.PermissionError):
            start(thread.name, CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 0)
        self.enqueue_post.assert_not_called()


@requires_gmail_thread
class TestThroughTheRequestHandler(_ApiTestCase):
    """
    Calling the functions directly says nothing about whether a browser or an add-on can
    reach them. These go through the request handler: its whitelist and its HTTP method check.
    """

    def _call(self, method, name, **form):
        """Run the endpoint the way the request handler does for an HTTP request with these parameters."""
        with (
            patch.object(frappe.local, "request", MagicMock(method=method), create=True),
            # the handler reads frappe.form_dict, which other tests of this suite replace outright
            patch.object(frappe, "form_dict", frappe._dict(form)),
        ):
            return execute_cmd(f"{API}.{name}")

    def test_reading_works_over_get(self):
        thread = make_test_thread("fsc-http-read", emails=0)
        add_test_email(thread, 1, email_message_id="fsc-http-1@mail.example.com")
        mirror = make_test_mirror(thread.name)
        # a list in a query string arrives as JSON text
        found = self._call(
            "GET", "find_thread", thread_id="fsc-http-other", message_ids='["<fsc-http-1@mail.example.com>"]'
        )
        self.assertEqual((found["thread"]["name"], found["mirror"]["name"]), (thread.name, mirror.name))
        self.assertEqual(self._call("GET", "get_status", thread=thread.name)["mirror"]["name"], mirror.name)

    def test_list_in_a_request_body_may_hold_entries_that_are_not_text(self):
        """A JSON body carries a real list. The handler checks arguments against the annotations before the
        function runs, and must leave it to the function to drop what is not a Message-ID."""
        thread = make_test_thread("fsc-http-mixed", emails=0)
        add_test_email(thread, 1, email_message_id="fsc-http-mixed@mail.example.com")
        found = self._call(
            "POST",
            "find_thread",
            thread_id="fsc-http-mixed-other",
            message_ids=[None, 5, ["nested"], "<fsc-http-mixed@mail.example.com>"],
        )
        self.assertEqual(found["thread"]["name"], thread.name)

    def test_changing_a_mirror_works_over_post(self):
        thread = make_test_thread("fsc-http-write")
        name = self._call("POST", "start", thread=thread.name, channel=CHANNEL)
        self.assertEqual(frappe.db.get_value(MIRROR, name, ["gmail_thread", "status"]), (thread.name, "Active"))
        self._call("POST", "stop", thread=thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, name, "status"), "Stopped")
        frappe.db.set_value(MIRROR, name, {"status": "Failed", "last_error": "boom"})
        self._call("POST", "retry", thread=thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, name, ["status", "last_error"]), ("Active", ""))

    def test_changing_a_mirror_is_refused_over_get(self):
        """A link or an image tag can make a signed-in browser send a GET."""
        thread = make_test_thread("fsc-http-get")
        with self.assertRaises(frappe.PermissionError):
            self._call("GET", "start", thread=thread.name, channel=CHANNEL)
        self.assertEqual(self.mirrors_of(thread), 0)

        active = make_test_mirror(thread.name)
        with self.assertRaises(frappe.PermissionError):
            self._call("GET", "stop", thread=thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, active.name, "status"), "Active")

        frappe.db.set_value(MIRROR, active.name, {"status": "Failed", "last_error": "boom"})
        with self.assertRaises(frappe.PermissionError):
            self._call("GET", "retry", thread=thread.name)
        self.assertEqual(frappe.db.get_value(MIRROR, active.name, ["status", "last_error"]), ("Failed", "boom"))
        self.enqueue_post.assert_not_called()
