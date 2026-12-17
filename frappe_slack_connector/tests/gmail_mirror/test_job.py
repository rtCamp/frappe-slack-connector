import contextlib
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.file_lock import LockTimeoutError

from frappe_slack_connector.gmail_mirror import MIRROR, MIRROR_MESSAGE
from frappe_slack_connector.gmail_mirror.job import (
    LOCK_TIMEOUT,
    MAX_RETRIES,
    POST_INTERVAL_SECONDS,
    enqueue_post,
    post_missing,
    retry_pending,
)
from frappe_slack_connector.tests import TEST_SLACK_CHANNEL_ID, build_slack_client_mock
from frappe_slack_connector.tests.gmail_mirror import (
    add_test_email,
    api_error,
    channel_info,
    make_test_mirror,
    make_test_thread,
    requires_gmail_thread,
    set_mirroring,
)

JOB = "frappe_slack_connector.gmail_mirror.job"
PERMALINK = "https://example.slack.com/archives/C0TEST/p1700000000000001"


@contextlib.contextmanager
def _no_lock(name, timeout):
    yield


def _posted_keys(mirror):
    return frappe.get_all(MIRROR_MESSAGE, filters={"parent": mirror}, order_by="idx", pluck="email_key")


def _state(mirror):
    return frappe.db.get_value(MIRROR, mirror, ["status", "retry_count", "last_error", "thread_ts"], as_dict=True)


class _JobTestCase(IntegrationTestCase):
    """
    The Slack client is a mock that hands out a new ts per post. Commits and
    rollbacks are held back (the fixtures live in the test's open transaction
    and a real rollback in the failure path would erase them), and so is the lock.
    """

    def setUp(self):
        super().setUp()
        set_mirroring(True)
        self.client = build_slack_client_mock()
        self.posts = 0

        def post(**kwargs):
            self.posts += 1
            return {"ok": True, "ts": f"1700000000.{self.posts:06d}"}

        self.client.chat_postMessage.side_effect = post
        for target, replacement in (
            (f"{JOB}.mirror_client", {"return_value": self.client}),
            (f"{JOB}.time.sleep", {}),
            (f"{JOB}.frappe.db.commit", {}),
            (f"{JOB}.frappe.db.rollback", {}),
            (f"{JOB}.job_lock", {"new": _no_lock}),
            (f"{JOB}.generate_error_log", {}),
        ):
            patcher = patch(target, **replacement)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            setattr(self, target.rsplit(".", 1)[1], mock)

    def calls(self):
        return self.client.chat_postMessage.call_args_list


@requires_gmail_thread
class TestPostMissing(_JobTestCase):
    def test_first_run_posts_parent_then_one_reply_per_email_in_order(self):
        thread = make_test_thread("fsc-job-first", emails=3)
        mirror = make_test_mirror(thread.name)
        post_missing(mirror.name)
        calls = self.calls()
        self.assertEqual(len(calls), 4)
        self.assertNotIn("thread_ts", calls[0].kwargs)
        self.assertEqual({c.kwargs["channel"] for c in calls}, {TEST_SLACK_CHANNEL_ID})
        thread_ts = _state(mirror.name).thread_ts
        self.assertEqual(thread_ts, "1700000000.000001")
        self.assertEqual([c.kwargs["thread_ts"] for c in calls[1:]], [thread_ts] * 3)
        self.assertEqual([c.kwargs["text"] for c in calls[1:]], [f"Sender {n}: Body {n}" for n in (1, 2, 3)])
        self.assertEqual(_posted_keys(mirror.name), [f"fsc-job-first-m{n}" for n in (1, 2, 3)])
        self.assertEqual(
            [row.email_key for row in frappe.get_doc(MIRROR, mirror.name).messages],
            [f"fsc-job-first-m{n}" for n in (1, 2, 3)],
        )
        self.assertEqual(
            frappe.get_all(MIRROR_MESSAGE, filters={"parent": mirror.name}, order_by="idx", pluck="slack_ts"),
            ["1700000000.000002", "1700000000.000003", "1700000000.000004"],
        )
        for call in calls:
            self.assertIs(call.kwargs["unfurl_links"], False)
            self.assertIs(call.kwargs["unfurl_media"], False)

    def test_pauses_between_replies_but_not_before_the_first(self):
        thread = make_test_thread("fsc-job-pace", emails=3)
        post_missing(make_test_mirror(thread.name).name)
        self.assertEqual([c.args for c in self.sleep.call_args_list], [(POST_INTERVAL_SECONDS,)] * 2)

    def test_new_email_adds_exactly_one_reply_to_the_same_thread(self):
        thread = make_test_thread("fsc-job-new", emails=2)
        mirror = make_test_mirror(thread.name)
        post_missing(mirror.name)
        add_test_email(thread, 3)
        post_missing(mirror.name)
        self.assertEqual(len(self.calls()), 4)
        self.assertEqual(self.calls()[-1].kwargs["thread_ts"], _state(mirror.name).thread_ts)
        self.assertEqual(self.calls()[-1].kwargs["text"], "Sender 3: Body 3")

    def test_emails_are_posted_oldest_first_whatever_their_row_order(self):
        thread = make_test_thread("fsc-job-order", emails=2)
        add_test_email(thread, 3, date_and_time="2026-01-01 08:00:00")
        post_missing(make_test_mirror(thread.name).name)
        self.assertEqual([c.kwargs["text"][:8] for c in self.calls()[1:]], ["Sender 3", "Sender 1", "Sender 2"])

    def test_never_writes_to_the_gmail_thread(self):
        thread = make_test_thread("fsc-job-readonly", emails=2)
        before = frappe.db.get_value("Gmail Thread", thread.name, "modified")
        post_missing(make_test_mirror(thread.name).name)
        self.assertEqual(frappe.db.get_value("Gmail Thread", thread.name, "modified"), before)

    def test_a_run_leaves_the_time_the_mirror_was_last_started_or_stopped(self):
        """ "modified" tells which of a thread's stopped mirrors was stopped last; what a run notes must not move it."""
        thread = make_test_thread("fsc-job-modified", emails=2)
        mirror = make_test_mirror(thread.name, retry_count=1, last_error="Slack error: internal_error")
        frappe.db.set_value(MIRROR, mirror.name, "modified", "2026-01-01 10:00:00", update_modified=False)
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.thread_ts, state.retry_count, state.last_error or ""), ("1700000000.000001", 0, ""))
        self.assertEqual(str(frappe.db.get_value(MIRROR, mirror.name, "modified")), "2026-01-01 10:00:00")

    def test_thread_without_emails_posts_only_the_parent(self):
        thread = make_test_thread("fsc-job-empty", emails=0)
        mirror = make_test_mirror(thread.name)
        post_missing(mirror.name)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(_state(mirror.name).status, "Active")

    def test_failed_or_stopped_mirror_is_left_alone(self):
        thread = make_test_thread("fsc-job-idle", emails=2)
        for status in ("Failed", "Stopped"):
            with self.subTest(status=status):
                post_missing(make_test_mirror(thread.name, status=status).name)
                self.client.chat_postMessage.assert_not_called()
                self.client.conversations_info.assert_not_called()

    def test_does_nothing_when_the_feature_is_off(self):
        thread = make_test_thread("fsc-job-off", emails=2)
        mirror = make_test_mirror(thread.name)
        set_mirroring(False)
        post_missing(mirror.name)
        self.client.chat_postMessage.assert_not_called()

    def test_missing_mirror_is_ignored(self):
        post_missing("SLACK-MIRROR-GONE")
        self.client.chat_postMessage.assert_not_called()
        self.generate_error_log.assert_not_called()

    def test_stop_during_the_pause_between_replies_is_noticed_before_the_next_post(self):
        thread = make_test_thread("fsc-job-stop-pause", emails=3)
        mirror = make_test_mirror(thread.name)
        self.sleep.side_effect = lambda seconds: frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")
        post_missing(mirror.name)
        self.assertEqual(_posted_keys(mirror.name), ["fsc-job-stop-pause-m1"])

    def test_status_is_read_in_a_fresh_transaction_before_each_post(self):
        """A Stop committed by the form's request is only visible to a transaction started after it."""
        thread = make_test_thread("fsc-job-fresh", emails=2)
        mirror = make_test_mirror(thread.name, thread_ts="9.1", permalink=PERMALINK)
        order = []
        self.commit.side_effect = lambda: order.append("commit")
        self.client.chat_postMessage.side_effect = lambda **kwargs: order.append("post") or {"ok": True, "ts": "9.2"}
        post_missing(mirror.name)
        # per email: a commit to start afresh, the post, the commit that records it;
        # then one more to look at the mirror afresh before the run ends
        self.assertEqual(order, ["commit", "post", "commit"] * 2 + ["commit"])

    def test_email_that_syncs_during_a_run_is_posted_by_that_run(self):
        thread = make_test_thread("fsc-job-pickup", emails=1)
        mirror = make_test_mirror(thread.name)
        added = []

        def post(**kwargs):
            if "thread_ts" in kwargs and not added:
                added.append(add_test_email(thread, 2))
            return {"ok": True, "ts": f"8.{len(self.calls())}"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        self.assertEqual(_posted_keys(mirror.name), ["fsc-job-pickup-m1", "fsc-job-pickup-m2"])

    def test_runs_under_a_lock_named_after_the_mirror(self):
        thread = make_test_thread("fsc-job-lockname", emails=1)
        mirror = make_test_mirror(thread.name)
        names = []

        @contextlib.contextmanager
        def lock(name, timeout):
            names.append((name, timeout))
            yield

        with patch(f"{JOB}.job_lock", lock):
            post_missing(mirror.name)
        self.assertEqual(names, [(f"gmail_mirror_{mirror.name}", LOCK_TIMEOUT)])

    def test_stop_during_a_run_leaves_the_rest_unposted(self):
        thread = make_test_thread("fsc-job-stop", emails=3)
        mirror = make_test_mirror(thread.name)

        def post(**kwargs):
            if "thread_ts" in kwargs:  # the first reply: someone presses Stop right after it
                frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")
            return {"ok": True, "ts": "2.1"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        self.assertEqual(_posted_keys(mirror.name), ["fsc-job-stop-m1"])
        self.assertEqual(_state(mirror.name).status, "Stopped")

    def test_stop_during_the_channel_check_holds_back_the_parent_message(self):
        """The channel check can wait out a rate limit; a Stop pressed meanwhile applies to the parent too."""
        thread = make_test_thread("fsc-job-stop-check", emails=2)
        mirror = make_test_mirror(thread.name)

        def info(**kwargs):
            frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")
            return channel_info()

        self.client.conversations_info.side_effect = info
        post_missing(mirror.name)
        self.client.chat_postMessage.assert_not_called()
        self.assertIsNone(_state(mirror.name).thread_ts)

    def test_switching_the_feature_off_during_a_run_stops_the_posting(self):
        thread = make_test_thread("fsc-job-switch", emails=3)
        mirror = make_test_mirror(thread.name)

        def post(**kwargs):
            if "thread_ts" in kwargs:  # the first reply: the switch is turned off right after it
                set_mirroring(False)
            return {"ok": True, "ts": "5.1"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        self.assertEqual(_posted_keys(mirror.name), ["fsc-job-switch-m1"])
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count), ("Active", 1))
        self.assertEqual(state.last_error, "Mirroring was switched off before every email was posted.")

    def test_mirror_cut_short_by_the_switch_catches_up_once_it_is_on_again(self):
        """Nothing else would run it again: Retry and Start both refuse an Active mirror."""
        thread = make_test_thread("fsc-job-switch-back", emails=3)
        mirror = make_test_mirror(thread.name)

        def post(**kwargs):
            if "thread_ts" in kwargs and not _posted_keys(mirror.name):
                set_mirroring(False)
            return {"ok": True, "ts": f"5.{len(self.calls())}"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        with patch(f"{JOB}.enqueue_post") as enqueue:
            retry_pending()  # still off: nothing is queued, no retry is used up
            enqueue.assert_not_called()
            set_mirroring(True)
            retry_pending()
            self.assertIn(mirror.name, [c.args[0] for c in enqueue.call_args_list])
        post_missing(mirror.name, scheduled=True)
        self.assertEqual(_posted_keys(mirror.name), [f"fsc-job-switch-back-m{n}" for n in (1, 2, 3)])
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error or ""), ("Active", 0, ""))

    def test_switch_turned_off_during_the_channel_check_holds_back_the_parent_and_is_left_for_later(self):
        thread = make_test_thread("fsc-job-switch-check", emails=1)
        mirror = make_test_mirror(thread.name)

        def info(**kwargs):
            set_mirroring(False)
            return channel_info()

        self.client.conversations_info.side_effect = info
        post_missing(mirror.name)
        self.client.chat_postMessage.assert_not_called()
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.thread_ts), ("Active", 1, None))

    def test_stop_during_a_run_is_not_left_for_the_retry_schedule(self):
        thread = make_test_thread("fsc-job-stop-clean", emails=2)
        mirror = make_test_mirror(thread.name)

        def post(**kwargs):
            if "thread_ts" in kwargs:
                frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")
            return {"ok": True, "ts": "2.2"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error or ""), ("Stopped", 0, ""))

    def test_stop_during_the_parent_post_still_stores_its_ts(self):
        """The parent message is in Slack: Send again must be able to continue that thread, not start another."""
        thread = make_test_thread("fsc-job-stop-parent", emails=2)
        mirror = make_test_mirror(thread.name)

        def post(**kwargs):
            frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")
            return {"ok": True, "ts": "4.4"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.thread_ts), ("Stopped", "4.4"))
        self.assertEqual(_posted_keys(mirror.name), [])

    def test_mirror_already_waiting_for_a_retry_keeps_its_count_when_the_switch_cuts_it_short(self):
        thread = make_test_thread("fsc-job-switch-keep", emails=2)
        mirror = make_test_mirror(thread.name, thread_ts="3.3", retry_count=3, last_error="Slack error: internal_error")

        def post(**kwargs):
            set_mirroring(False)
            return {"ok": True, "ts": "3.4"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name, scheduled=True)
        state = _state(mirror.name)
        self.assertEqual((state.retry_count, state.last_error), (3, "Slack error: internal_error"))

    def test_success_clears_a_retry_count_left_without_an_error_text_and_the_reverse(self):
        thread = make_test_thread("fsc-job-clear", emails=0)
        for left in ({"retry_count": 2, "last_error": ""}, {"retry_count": 0, "last_error": "old"}):
            with self.subTest(left=left):
                mirror = make_test_mirror(thread.name, thread_ts="2.9", **left)
                post_missing(mirror.name)
                state = _state(mirror.name)
                self.assertEqual((state.retry_count, state.last_error or ""), (0, ""))

    def test_parent_ts_is_written_right_after_a_commit(self):
        """
        Under snapshot isolation a row changed since this transaction first read it cannot be
        written. The parent post can take seconds, so its ts is stored in a transaction of its
        own: losing it would make the next run post a second parent message.
        """
        thread = make_test_thread("fsc-job-parent-ts", emails=0)
        mirror = make_test_mirror(thread.name)
        order = []
        real_set_value = frappe.db.set_value

        def set_value(doctype, name, field, *args, **kwargs):
            if doctype == MIRROR and (field == "thread_ts" or (isinstance(field, dict) and "thread_ts" in field)):
                order.append("write thread_ts")
            return real_set_value(doctype, name, field, *args, **kwargs)

        self.commit.side_effect = lambda: order.append("commit")
        self.client.chat_postMessage.side_effect = lambda **kwargs: order.append("post") or {"ok": True, "ts": "7.1"}
        with patch(f"{JOB}.frappe.db.set_value", side_effect=set_value):
            post_missing(mirror.name)
        at = order.index("write thread_ts")
        self.assertEqual(order[at - 2 : at + 2], ["post", "commit", "write thread_ts", "commit"])
        self.assertEqual(_state(mirror.name).thread_ts, "7.1")

    def test_note_left_by_a_run_that_gave_up_waiting_is_cleared_by_the_run_it_waited_for(self):
        """The waiting run timed out and marked the mirror while this one was posting; this one succeeded."""
        thread = make_test_thread("fsc-job-waiter", emails=2)
        mirror = make_test_mirror(thread.name)

        def post(**kwargs):
            frappe.db.set_value(
                MIRROR,
                mirror.name,
                {"retry_count": 1, "last_error": "Timed out waiting for an earlier run of this mirror."},
            )
            return {"ok": True, "ts": f"6.{len(self.calls())}"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error or ""), ("Active", 0, ""))
        self.assertEqual(len(_posted_keys(mirror.name)), 2)

    def test_fallback_text_is_sent_unparsed(self):
        """The fallback text carries email text too: without parse="none" Slack turns a bare URL in it into a link."""
        thread = make_test_thread("fsc-job-literal", emails=1)
        post_missing(make_test_mirror(thread.name).name)
        self.assertEqual(len(self.calls()), 2)
        for call in self.calls():
            self.assertIs(call.kwargs["mrkdwn"], False)
            self.assertEqual(call.kwargs["parse"], "none")


@requires_gmail_thread
class TestSlackThreadLink(_JobTestCase):
    """The link to the Slack thread is kept on the mirror, for whoever shows the mirror's state."""

    def setUp(self):
        super().setUp()
        self.client.chat_getPermalink.return_value = {"ok": True, "permalink": PERMALINK}

    def link(self, mirror):
        return frappe.db.get_value(MIRROR, mirror, "permalink")

    def test_first_run_keeps_the_link_to_the_parent_message(self):
        thread = make_test_thread("fsc-link-first", emails=2)
        mirror = make_test_mirror(thread.name)
        post_missing(mirror.name)
        self.assertEqual(self.link(mirror.name), PERMALINK)
        self.client.chat_getPermalink.assert_called_once_with(
            channel=TEST_SLACK_CHANNEL_ID, message_ts=_state(mirror.name).thread_ts
        )

    def test_link_is_there_before_the_first_email_is_posted(self):
        """A client that waits for the link learns from it that the Slack thread exists."""
        thread = make_test_thread("fsc-link-early", emails=2)
        mirror = make_test_mirror(thread.name)
        seen = []

        def post(**kwargs):
            seen.append(self.link(mirror.name))
            return {"ok": True, "ts": f"1700000000.{len(seen):06d}"}

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        self.assertEqual(seen, [None, PERMALINK, PERMALINK])

    def test_later_run_does_not_ask_slack_for_the_link_again(self):
        thread = make_test_thread("fsc-link-once", emails=1)
        mirror = make_test_mirror(thread.name)
        post_missing(mirror.name)
        add_test_email(thread, 2)
        post_missing(mirror.name)
        self.assertEqual(self.client.chat_getPermalink.call_count, 1)
        self.assertEqual(self.link(mirror.name), PERMALINK)

    def test_mirror_without_a_link_gets_it_on_its_next_run_without_a_second_parent(self):
        thread = make_test_thread("fsc-link-late", emails=1)
        mirror = make_test_mirror(thread.name, thread_ts="1699999999.000100")
        post_missing(mirror.name)
        self.assertEqual(self.link(mirror.name), PERMALINK)
        self.client.chat_getPermalink.assert_called_once_with(
            channel=TEST_SLACK_CHANNEL_ID, message_ts="1699999999.000100"
        )
        self.assertEqual([c.kwargs.get("thread_ts") for c in self.calls()], ["1699999999.000100"])

    def test_slack_refusing_the_link_does_not_hold_up_or_fail_the_mirror(self):
        self.client.chat_getPermalink.side_effect = api_error("internal_error")
        thread = make_test_thread("fsc-link-refused", emails=2)
        mirror = make_test_mirror(thread.name)
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error or ""), ("Active", 0, ""))
        self.assertEqual(len(_posted_keys(mirror.name)), 2)
        self.assertIsNone(self.link(mirror.name))
        self.generate_error_log.assert_called_once()
        self.rollback.assert_not_called()

    def test_refusal_on_a_later_run_is_not_logged_again(self):
        """Every run of a mirror without a link asks for it: a link Slack never gives must not fill the Error Log."""
        self.client.chat_getPermalink.side_effect = api_error("message_not_found")
        thread = make_test_thread("fsc-link-quiet", emails=1)
        mirror = make_test_mirror(thread.name, thread_ts="1699999999.000200")
        post_missing(mirror.name)
        add_test_email(thread, 2)
        post_missing(mirror.name)
        self.assertEqual(self.client.chat_getPermalink.call_count, 2)
        self.generate_error_log.assert_not_called()
        self.assertEqual(len(_posted_keys(mirror.name)), 2)
        self.assertEqual(_state(mirror.name).status, "Active")

    def test_link_that_cannot_be_stored_on_a_later_run_is_not_logged_again(self):
        """Like a refusal by Slack: while the link is missing every run tries, and only the first may log."""
        thread = make_test_thread("fsc-link-db-quiet", emails=1)
        mirror = make_test_mirror(thread.name, thread_ts="1699999999.000300")
        real_set_value = frappe.db.set_value

        def set_value(doctype, name, field, *args, **kwargs):
            if isinstance(field, dict) and "permalink" in field:
                raise frappe.db.DataError("Data too long for column 'permalink'")
            return real_set_value(doctype, name, field, *args, **kwargs)

        with patch(f"{JOB}.frappe.db.set_value", side_effect=set_value):
            post_missing(mirror.name)
        self.generate_error_log.assert_not_called()
        self.rollback.assert_called_once()
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error or ""), ("Active", 0, ""))
        self.assertEqual(len(_posted_keys(mirror.name)), 1)

    def test_link_that_cannot_be_stored_does_not_hold_up_or_fail_the_mirror(self):
        thread = make_test_thread("fsc-link-db", emails=2)
        mirror = make_test_mirror(thread.name)
        real_set_value = frappe.db.set_value

        def set_value(doctype, name, field, *args, **kwargs):
            if isinstance(field, dict) and "permalink" in field:
                raise frappe.db.DataError("Data too long for column 'permalink'")
            return real_set_value(doctype, name, field, *args, **kwargs)

        with patch(f"{JOB}.frappe.db.set_value", side_effect=set_value):
            post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error or ""), ("Active", 0, ""))
        self.assertEqual(len(_posted_keys(mirror.name)), 2)
        self.assertEqual(state.thread_ts, "1700000000.000001")
        self.assertIsNone(self.link(mirror.name))
        self.generate_error_log.assert_called_once()

    def test_answer_that_is_not_a_web_link_is_not_kept(self):
        answers = (
            {"ok": True},
            {"ok": True, "permalink": None},
            {"ok": True, "permalink": ""},
            {"ok": True, "permalink": "javascript:alert(1)"},
            {"ok": True, "permalink": "http://example.slack.com/archives/C0TEST/p1"},
            {"ok": True, "permalink": ["https://example.slack.com/archives/C0TEST/p1"]},
            {"ok": True, "permalink": "https://example.slack.com/archives/C0TEST/p1?" + "x" * 500},
        )
        for n, answer in enumerate(answers):
            with self.subTest(answer=answer):
                self.client.chat_getPermalink.return_value = answer
                thread = make_test_thread(f"fsc-link-odd-{n}", emails=1)
                mirror = make_test_mirror(thread.name)
                post_missing(mirror.name)
                self.assertIsNone(self.link(mirror.name))
                self.assertEqual(_state(mirror.name).status, "Active")
                self.assertEqual(len(_posted_keys(mirror.name)), 1)


@requires_gmail_thread
class TestFailures(_JobTestCase):
    def test_temporary_failure_keeps_the_mirror_active_and_resumes_in_the_same_thread(self):
        thread = make_test_thread("fsc-job-resume", emails=3)
        mirror = make_test_mirror(thread.name)
        self.client.chat_postMessage.side_effect = [
            {"ok": True, "ts": "1.1"},
            {"ok": True, "ts": "1.2"},
            api_error("internal_error"),
        ]
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.thread_ts), ("Active", 1, "1.1"))
        self.assertEqual(state.last_error, "Slack error: internal_error")
        self.assertEqual(_posted_keys(mirror.name), ["fsc-job-resume-m1"])

        self.client.chat_postMessage.side_effect = [{"ok": True, "ts": "1.3"}, {"ok": True, "ts": "1.4"}]
        post_missing(mirror.name)
        retried = self.calls()[3:]
        # the same Slack thread, no second parent message
        self.assertEqual([c.kwargs["thread_ts"] for c in retried], ["1.1", "1.1"])
        self.assertEqual(_posted_keys(mirror.name), [f"fsc-job-resume-m{n}" for n in (1, 2, 3)])
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error or ""), ("Active", 0, ""))

    def test_a_failed_run_leaves_the_time_the_mirror_was_last_started_or_stopped(self):
        thread = make_test_thread("fsc-job-modified-failed", emails=1)
        mirror = make_test_mirror(thread.name)
        frappe.db.set_value(MIRROR, mirror.name, "modified", "2026-01-01 10:00:00", update_modified=False)
        self.client.chat_postMessage.side_effect = api_error("internal_error")
        post_missing(mirror.name)
        self.assertEqual(_state(mirror.name).retry_count, 1)
        self.assertEqual(str(frappe.db.get_value(MIRROR, mirror.name, "modified")), "2026-01-01 10:00:00")

    def test_failed_parent_post_is_retried_as_a_parent(self):
        thread = make_test_thread("fsc-job-parent", emails=1)
        mirror = make_test_mirror(thread.name)
        self.client.chat_postMessage.side_effect = api_error("internal_error")
        post_missing(mirror.name)
        self.assertIsNone(_state(mirror.name).thread_ts)
        self.client.chat_postMessage.side_effect = [{"ok": True, "ts": "3.1"}, {"ok": True, "ts": "3.2"}]
        post_missing(mirror.name)
        self.assertEqual(_state(mirror.name).thread_ts, "3.1")
        self.assertEqual(_posted_keys(mirror.name), ["fsc-job-parent-m1"])

    def test_last_allowed_failed_retry_fails_the_mirror(self):
        thread = make_test_thread("fsc-job-giveup", emails=1)
        mirror = make_test_mirror(thread.name, retry_count=MAX_RETRIES - 1)
        self.client.chat_postMessage.side_effect = api_error("internal_error")
        post_missing(mirror.name, scheduled=True)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count), ("Failed", MAX_RETRIES))

    def test_only_scheduled_retries_use_up_the_retry_budget(self):
        """Several emails arriving during a short Slack outage must not fail the mirror within seconds."""
        thread = make_test_thread("fsc-job-burst", emails=1)
        mirror = make_test_mirror(thread.name)
        self.client.chat_postMessage.side_effect = api_error("internal_error")
        for _ in range(MAX_RETRIES + 2):
            post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count), ("Active", 1))
        post_missing(mirror.name, scheduled=True)
        self.assertEqual(_state(mirror.name).retry_count, 2)

    def test_waiting_too_long_for_the_lock_does_not_use_up_the_retry_budget(self):
        """The lock is held by a run that is alive; this one only asks to be run again."""
        thread = make_test_thread("fsc-job-lock-budget", emails=1)
        mirror = make_test_mirror(thread.name, retry_count=MAX_RETRIES - 1)
        with patch(f"{JOB}.job_lock", side_effect=LockTimeoutError):
            post_missing(mirror.name, scheduled=True)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count), ("Active", MAX_RETRIES - 1))

    def test_permanent_slack_error_fails_at_once_with_a_readable_reason(self):
        thread = make_test_thread("fsc-job-fatal", emails=1)
        mirror = make_test_mirror(thread.name)
        self.client.chat_postMessage.side_effect = api_error("not_in_channel")
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count), ("Failed", 0))
        self.assertEqual(state.last_error, "Invite the Slack bot to #test-fsc first.")

    def test_channel_shared_externally_after_start_fails_and_posts_nothing(self):
        thread = make_test_thread("fsc-job-shared", emails=2)
        mirror = make_test_mirror(thread.name, thread_ts="4.1")
        self.client.conversations_info.return_value = channel_info(is_ext_shared=True)
        post_missing(mirror.name)
        self.client.chat_postMessage.assert_not_called()
        state = _state(mirror.name)
        self.assertEqual(state.status, "Failed")
        self.assertEqual(
            state.last_error,
            "Slack channel #test-fsc is shared with another organisation. Email threads cannot be mirrored there.",
        )

    def test_deleted_thread_fails_the_mirror(self):
        mirror = make_test_mirror("fsc-job-gone")
        post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.last_error), ("Failed", "The email thread no longer exists."))

    def test_lock_timeout_counts_as_a_temporary_failure(self):
        thread = make_test_thread("fsc-job-lock", emails=1)
        mirror = make_test_mirror(thread.name)
        with patch(f"{JOB}.job_lock", side_effect=LockTimeoutError):
            post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count), ("Active", 1))
        self.assertEqual(state.last_error, "Timed out waiting for an earlier run of this mirror.")

    def test_unexpected_error_is_swallowed_logged_once_and_retried(self):
        thread = make_test_thread("fsc-job-boom", emails=1)
        mirror = make_test_mirror(thread.name)
        self.client.chat_postMessage.side_effect = RuntimeError("boom")
        post_missing(mirror.name)
        self.generate_error_log.assert_called_once()
        self.rollback.assert_called_once()
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error), ("Active", 1, "boom"))

    def test_failure_does_not_reopen_a_mirror_stopped_meanwhile(self):
        thread = make_test_thread("fsc-job-stopfail", emails=1)
        mirror = make_test_mirror(thread.name)

        def post(**kwargs):
            frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")
            raise api_error("not_in_channel")

        self.client.chat_postMessage.side_effect = post
        post_missing(mirror.name)
        self.assertEqual(_state(mirror.name).status, "Stopped")

    def test_stop_that_lands_after_the_failed_run_read_the_mirror_is_kept(self):
        """The failed run saw the mirror as Active; a Stop committed before it writes must not become Failed."""
        thread = make_test_thread("fsc-job-stop-race", emails=1)
        mirror = make_test_mirror(thread.name)
        self.client.chat_postMessage.side_effect = api_error("not_in_channel")
        real_get_value = frappe.db.get_value

        def get_value(doctype, filters=None, fieldname="name", *args, **kwargs):
            value = real_get_value(doctype, filters, fieldname, *args, **kwargs)
            if doctype == MIRROR and fieldname == ["status", "retry_count", "channel_name"]:
                frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")  # Stop commits right after this read
            return value

        with patch(f"{JOB}.frappe.db.get_value", side_effect=get_value):
            post_missing(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.last_error or ""), ("Stopped", ""))

    def test_failure_is_recorded_before_the_lock_is_released(self):
        """Once the lock is free a later run may succeed; a failure written after that would overwrite its result."""
        thread = make_test_thread("fsc-job-lock-fail", emails=1)
        mirror = make_test_mirror(thread.name)
        held, seen = [], []

        @contextlib.contextmanager
        def lock(name, timeout):
            held.append(name)
            try:
                yield
            finally:
                held.pop()

        real_set_value = frappe.db.set_value

        def set_value(doctype, *args, **kwargs):
            if doctype == MIRROR:
                seen.append(bool(held))
            return real_set_value(doctype, *args, **kwargs)

        self.client.chat_postMessage.side_effect = api_error("internal_error")
        with patch(f"{JOB}.job_lock", lock), patch(f"{JOB}.frappe.db.set_value", side_effect=set_value):
            post_missing(mirror.name)
        self.assertEqual(seen, [True])  # the one write of this run: the failure
        self.assertEqual(_state(mirror.name).retry_count, 1)

    def test_lock_that_fails_to_release_does_not_count_the_failure_twice(self):
        thread = make_test_thread("fsc-job-release", emails=1)
        mirror = make_test_mirror(thread.name, retry_count=1)

        @contextlib.contextmanager
        def lock(name, timeout):
            yield
            raise OSError("could not release the lock")

        self.client.chat_postMessage.side_effect = api_error("internal_error")
        with patch(f"{JOB}.job_lock", lock):
            post_missing(mirror.name, scheduled=True)
        state = _state(mirror.name)
        self.assertEqual((state.retry_count, state.last_error), (2, "Slack error: internal_error"))

    def test_never_raises_even_when_the_rollback_fails(self):
        thread = make_test_thread("fsc-job-norollback", emails=1)
        mirror = make_test_mirror(thread.name)
        self.client.chat_postMessage.side_effect = api_error("internal_error")
        self.rollback.side_effect = RuntimeError("connection lost")
        post_missing(mirror.name)  # must not raise
        self.assertEqual(self.generate_error_log.call_args.args[0], "Gmail thread mirror: could not record a failure")


@requires_gmail_thread
class TestRetryPending(_JobTestCase):
    def test_queues_only_active_mirrors_with_a_failed_run(self):
        waiting = make_test_mirror("fsc-retry-1", retry_count=2)
        others = [
            make_test_mirror("fsc-retry-2"),
            make_test_mirror("fsc-retry-3", status="Failed", retry_count=MAX_RETRIES),
            make_test_mirror("fsc-retry-4", status="Stopped", retry_count=1),
        ]
        with patch(f"{JOB}.enqueue_post") as enqueue:
            retry_pending()
        # other tests of this class leave mirrors behind in the same transaction, so only these four are judged
        queued = [c.args[0] for c in enqueue.call_args_list]
        self.assertEqual(queued.count(waiting.name), 1)
        self.assertTrue(all(c.kwargs == {"scheduled": True} for c in enqueue.call_args_list))
        self.assertFalse(set(queued) & {other.name for other in others})

    def test_enqueue_post_uses_the_long_queue_without_deduplication(self):
        """No job id: the lock serialises runs, and dropping a duplicate would lose an email that arrives mid-run."""
        with patch(f"{JOB}.frappe.enqueue") as enqueue:
            enqueue_post("SLACK-MIRROR-00001")
        enqueue.assert_called_once_with(
            f"{JOB}.post_missing", queue="long", mirror="SLACK-MIRROR-00001", scheduled=False
        )

    def test_enqueue_post_after_commit_waits_for_the_commit(self):
        with patch(f"{JOB}.frappe.enqueue") as enqueue, patch(f"{JOB}.frappe.db.after_commit") as after_commit:
            enqueue_post("SLACK-MIRROR-00001", after_commit=True, scheduled=True)
            enqueue.assert_not_called()
            (queue_now,) = after_commit.add.call_args.args
            queue_now()
        enqueue.assert_called_once_with(
            f"{JOB}.post_missing", queue="long", mirror="SLACK-MIRROR-00001", scheduled=True
        )

    def test_queue_failure_in_the_after_commit_callback_is_recorded_and_spares_the_callbacks_after_it(self):
        mirror = make_test_mirror("fsc-queue-down-later")
        callbacks = type(frappe.db.after_commit)()  # a real callback queue, holding only this test's callbacks
        ran = []
        with (
            patch.object(frappe.db, "after_commit", callbacks),
            patch(f"{JOB}.frappe.enqueue", side_effect=ConnectionError("queue is down")),
        ):
            enqueue_post(mirror.name, after_commit=True)
            callbacks.add(lambda: ran.append("the callback queued after ours"))
            self.assertEqual(_state(mirror.name).retry_count, 0)  # nothing happens before the commit
            callbacks.run()
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error), ("Active", 1, "queue is down"))
        self.assertEqual(ran, ["the callback queued after ours"])
        self.rollback.assert_not_called()

    def test_queue_failure_does_not_use_up_the_retry_budget(self):
        """It says nothing about Slack; only failed runs of the retry schedule count."""
        mirror = make_test_mirror("fsc-queue-budget", retry_count=MAX_RETRIES - 1)
        with patch(f"{JOB}.frappe.enqueue", side_effect=ConnectionError("queue is down")):
            enqueue_post(mirror.name, scheduled=True)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count), ("Active", MAX_RETRIES - 1))

    def test_mirror_whose_run_could_not_be_queued_is_left_to_the_retry_schedule(self):
        """Without a queued run or a recorded failure the mirror would sit idle until the next email."""
        mirror = make_test_mirror("fsc-queue-down")
        with patch(f"{JOB}.frappe.enqueue", side_effect=ConnectionError("queue is down")):
            enqueue_post(mirror.name)
        state = _state(mirror.name)
        self.assertEqual((state.status, state.retry_count, state.last_error), ("Active", 1, "queue is down"))
        # a rollback inside an after-commit callback would drop the callbacks still waiting
        self.rollback.assert_not_called()
