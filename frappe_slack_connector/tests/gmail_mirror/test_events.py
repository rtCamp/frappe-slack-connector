from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from frappe_slack_connector.gmail_mirror import MIRROR
from frappe_slack_connector.gmail_mirror.api import get_status
from frappe_slack_connector.tests.gmail_mirror import (
    add_test_email,
    make_test_mirror,
    make_test_thread,
    requires_gmail_thread,
    set_mirroring,
)

EVENTS = "frappe_slack_connector.gmail_mirror.events"


class _HookTestCase(IntegrationTestCase):
    """
    The hooks only leave work for after the commit. A test transaction never commits, so the
    callbacks are collected and `commit()` runs the ones the hooks left.
    """

    def setUp(self):
        super().setUp()
        set_mirroring(True)
        # A queue of its own: only what is added during the test, and Frappe's own callbacks are not run
        self.callbacks = type(frappe.db.after_commit)()
        for target, replacement in (
            (patch.object(frappe.db, "after_commit", self.callbacks), None),
            (patch(f"{EVENTS}.enqueue_post"), "enqueue_post"),
            (patch(f"{EVENTS}.generate_error_log"), "log"),
        ):
            mock = target.start()
            self.addCleanup(target.stop)
            if replacement:
                setattr(self, replacement, mock)

    def left_for_after_commit(self) -> list:
        return [
            fn for fn in self.callbacks._functions if getattr(getattr(fn, "func", None), "__module__", None) == EVENTS
        ]

    def commit(self) -> None:
        for callback in self.left_for_after_commit():
            callback()

    def queued(self) -> list[str]:
        return sorted(call.args[0] for call in self.enqueue_post.call_args_list)


@requires_gmail_thread
class TestOnThreadUpdate(_HookTestCase):
    """The thread is really saved, the way the Gmail sync saves it, so the hook registration is covered too."""

    def test_saving_a_mirrored_thread_queues_its_active_mirror_once_the_save_is_committed(self):
        thread = make_test_thread("fsc-event-active")
        mirror = make_test_mirror(thread.name)
        self.callbacks.reset()
        add_test_email(thread, 3)
        self.enqueue_post.assert_not_called()  # the job must not start before it can see the email
        self.assertEqual(len(self.left_for_after_commit()), 1)
        self.commit()
        self.enqueue_post.assert_called_once_with(mirror.name)

    def test_a_mirror_started_while_the_sync_was_saving_is_queued(self):
        """The sync's transaction cannot see a mirror committed after it began; the lookup waits for the commit."""
        thread = make_test_thread("fsc-event-late-start")
        self.callbacks.reset()
        add_test_email(thread, 3)
        mirror = make_test_mirror(thread.name)  # Send to Slack pressed before the sync commits
        self.commit()
        self.assertEqual(self.queued(), [mirror.name])

    def test_every_save_leaves_one_lookup_for_after_the_commit(self):
        thread = make_test_thread("fsc-event-count")
        make_test_mirror(thread.name)
        self.callbacks.reset()
        add_test_email(thread, 3)
        add_test_email(thread, 4)
        self.assertEqual(len(self.left_for_after_commit()), 2)

    def test_a_mirror_stopped_while_the_sync_was_saving_is_not_queued(self):
        thread = make_test_thread("fsc-event-late-stop")
        mirror = make_test_mirror(thread.name)
        self.callbacks.reset()
        add_test_email(thread, 3)
        frappe.db.set_value(MIRROR, mirror.name, "status", "Stopped")
        self.commit()
        self.enqueue_post.assert_not_called()

    def test_threads_without_an_active_mirror_queue_nothing(self):
        thread = make_test_thread("fsc-event-idle")
        make_test_mirror(thread.name, status="Stopped")
        make_test_mirror(thread.name, status="Failed")
        add_test_email(thread, 3)
        add_test_email(make_test_thread("fsc-event-unmirrored"), 3)
        self.commit()
        self.enqueue_post.assert_not_called()

    def test_only_the_saved_thread_is_queued(self):
        thread = make_test_thread("fsc-event-mine")
        mirror = make_test_mirror(thread.name)
        make_test_mirror(make_test_thread("fsc-event-other").name)
        self.callbacks.reset()
        add_test_email(thread, 3)
        self.commit()
        self.assertEqual(self.queued(), [mirror.name])

    def test_mirroring_switched_on_while_the_sync_was_saving_is_queued(self):
        """The sync's transaction cannot see a switch committed after it began; the switch is read after the
        commit. Switching on runs every active mirror once, and that run may finish before this email is committed."""
        thread = make_test_thread("fsc-event-late-switch")
        mirror = make_test_mirror(thread.name)
        set_mirroring(False)
        self.callbacks.reset()
        add_test_email(thread, 3)
        set_mirroring(True)
        self.commit()
        self.assertEqual(self.queued(), [mirror.name])

    def test_mirroring_switched_off_while_the_sync_was_saving_is_not_queued(self):
        thread = make_test_thread("fsc-event-late-off")
        make_test_mirror(thread.name)
        self.callbacks.reset()
        add_test_email(thread, 3)
        set_mirroring(False)
        self.commit()
        self.enqueue_post.assert_not_called()

    def test_a_failure_in_the_hook_does_not_break_the_save(self):
        """The hook runs inside the Gmail sync's save; raising there would make the sync skip the email."""
        thread = make_test_thread("fsc-event-broken")
        make_test_mirror(thread.name)
        with patch(f"{EVENTS}.partial", side_effect=RuntimeError("out of memory")):
            add_test_email(thread, 3)
        self.assertEqual(len(frappe.get_doc("Gmail Thread", thread.name).emails), 3)
        self.log.assert_called_once()

    def test_a_switch_that_cannot_be_read_after_the_commit_is_logged_and_not_raised(self):
        thread = make_test_thread("fsc-event-broken-switch")
        make_test_mirror(thread.name)
        self.callbacks.reset()
        add_test_email(thread, 3)
        with patch(f"{EVENTS}.is_switched_on", side_effect=RuntimeError("database is away")):
            self.commit()
        self.enqueue_post.assert_not_called()
        self.log.assert_called_once()

    def test_a_failure_after_the_commit_is_logged_and_not_raised(self):
        """Raised there, it would reach whoever committed: the Gmail sync, between two emails."""
        thread = make_test_thread("fsc-event-broken-later")
        make_test_mirror(thread.name)
        self.callbacks.reset()
        add_test_email(thread, 3)
        self.enqueue_post.side_effect = RuntimeError("queue is down")
        self.commit()
        self.log.assert_called_once()


@requires_gmail_thread
class TestOnThreadRename(_HookTestCase):
    """The thread is really renamed. A mirror knows its thread by name, held as text, which a rename does not follow."""

    def test_a_renamed_thread_keeps_its_mirror(self):
        thread = make_test_thread("fsc-rename-old")
        mirror = make_test_mirror(thread.name, thread_ts="9.1")
        stopped = make_test_mirror(thread.name, status="Stopped")
        other = make_test_mirror(make_test_thread("fsc-rename-bystander").name)
        frappe.rename_doc("Gmail Thread", thread.name, "fsc-rename-new", force=True, rebuild_search=False)
        row = frappe.db.get_value(MIRROR, mirror.name, ["gmail_thread", "status", "thread_ts"], as_dict=True)
        self.assertEqual((row.gmail_thread, row.status, row.thread_ts), ("fsc-rename-new", "Active", "9.1"))
        self.assertEqual(
            frappe.db.get_value(MIRROR, stopped.name, ["gmail_thread", "status"]), ("fsc-rename-new", "Stopped")
        )
        self.assertEqual(frappe.db.get_value(MIRROR, other.name, "gmail_thread"), "fsc-rename-bystander")
        self.log.assert_not_called()

    def test_a_rename_does_not_change_which_mirror_was_stopped_last(self):
        """The mirror shown for a thread is the one stopped last; following a rename is not a stop."""
        thread = make_test_thread("fsc-rename-order-old")
        stopped_last = make_test_mirror(thread.name, status="Stopped", thread_ts="9.1")
        created_last = make_test_mirror(thread.name, status="Stopped", channel_name="other-fsc")
        frappe.db.set_value(MIRROR, created_last.name, "modified", "2026-01-01 10:00:00", update_modified=False)
        frappe.db.set_value(MIRROR, stopped_last.name, "modified", "2026-01-02 10:00:00", update_modified=False)
        frappe.rename_doc("Gmail Thread", thread.name, "fsc-rename-order-new", force=True, rebuild_search=False)
        self.assertEqual(
            [str(frappe.db.get_value(MIRROR, m.name, "modified")) for m in (created_last, stopped_last)],
            ["2026-01-01 10:00:00", "2026-01-02 10:00:00"],
        )
        self.assertEqual(get_status("fsc-rename-order-new")["mirror"]["name"], stopped_last.name)
        self.log.assert_not_called()

    def test_new_emails_of_a_renamed_thread_still_reach_its_mirror(self):
        thread = make_test_thread("fsc-rename-flow")
        mirror = make_test_mirror(thread.name)
        frappe.rename_doc("Gmail Thread", thread.name, "fsc-rename-flow-new", force=True, rebuild_search=False)
        self.callbacks.reset()
        add_test_email(frappe.get_doc("Gmail Thread", "fsc-rename-flow-new"), 3)
        self.commit()
        self.assertEqual(self.queued(), [mirror.name])

    def test_a_thread_merged_into_a_mirrored_one_does_not_leave_it_two_live_mirrors(self):
        """Start allows one live mirror per thread; a merge must not get around that."""
        merged = make_test_thread("fsc-merge-from")
        target = make_test_thread("fsc-merge-into")
        active = make_test_mirror(merged.name, thread_ts="9.1")
        failed_thread = make_test_thread("fsc-merge-from-failed")
        failed = make_test_mirror(failed_thread.name, status="Failed", last_error="boom")
        kept = make_test_mirror(target.name, thread_ts="9.2")
        frappe.rename_doc("Gmail Thread", merged.name, target.name, merge=True, force=True, rebuild_search=False)
        frappe.rename_doc("Gmail Thread", failed_thread.name, target.name, merge=True, force=True, rebuild_search=False)
        self.assertEqual(frappe.db.get_value(MIRROR, active.name, ["gmail_thread", "status"]), (target.name, "Stopped"))
        self.assertEqual(
            frappe.db.get_value(MIRROR, failed.name, ["gmail_thread", "status", "last_error"]),
            (target.name, "Stopped", "boom"),
        )
        self.assertEqual(frappe.db.get_value(MIRROR, kept.name, ["gmail_thread", "status"]), (target.name, "Active"))

    def test_a_mirror_stopped_by_a_merge_is_the_one_stopped_last(self):
        """The merge stops the merged thread's live mirror, so that is the mirror shown for the thread it joins."""
        merged = make_test_thread("fsc-merge-order-from")
        target = make_test_thread("fsc-merge-order-into")
        live = make_test_mirror(merged.name, thread_ts="9.1")
        stopped_before = make_test_mirror(target.name, status="Stopped", channel_name="other-fsc")
        frappe.db.set_value(MIRROR, live.name, "modified", "2026-01-01 10:00:00", update_modified=False)
        frappe.db.set_value(MIRROR, stopped_before.name, "modified", "2026-01-02 10:00:00", update_modified=False)
        frappe.rename_doc("Gmail Thread", merged.name, target.name, merge=True, force=True, rebuild_search=False)
        self.assertEqual(get_status(target.name)["mirror"]["name"], live.name)
        self.assertEqual(str(frappe.db.get_value(MIRROR, stopped_before.name, "modified")), "2026-01-02 10:00:00")

    def test_a_failure_does_not_break_the_rename(self):
        thread = make_test_thread("fsc-rename-broken")
        make_test_mirror(thread.name)
        with patch(f"{EVENTS}.frappe.db.set_value", side_effect=RuntimeError("database is away")):
            frappe.rename_doc("Gmail Thread", thread.name, "fsc-rename-broken-new", force=True, rebuild_search=False)
        self.assertTrue(frappe.db.exists("Gmail Thread", "fsc-rename-broken-new"))
        # What is logged says which thread's mirrors were left behind
        self.log.assert_called_once()
        self.assertEqual(self.log.call_args.args, ("Gmail thread mirror: could not follow a renamed email thread",))
        self.assertEqual(self.log.call_args.kwargs["message"], "fsc-rename-broken to fsc-rename-broken-new")


@requires_gmail_thread
class TestOnSettingsUpdate(_HookTestCase):
    """Slack Settings is really saved, so the hook registration is covered too."""

    def switch(self, enabled: bool, **other_fields) -> None:
        settings = frappe.get_doc("Slack Settings")
        # Mandatory on the form; a site where Slack was never set up has neither
        for token in ("slack_bot_token", "slack_signing_token"):
            if not settings.get(token):
                settings.set(token, "test-token")
        settings.update({"enable_gmail_thread_mirroring": int(enabled), **other_fields})
        settings.save()

    def mirrors(self, tag: str) -> list[str]:
        """Two active mirrors, one stopped, one failed; the names of the active ones."""
        active = [make_test_mirror(make_test_thread(f"fsc-switch-{tag}-{n}").name).name for n in (1, 2)]
        make_test_mirror(make_test_thread(f"fsc-switch-{tag}-3").name, status="Stopped")
        make_test_mirror(make_test_thread(f"fsc-switch-{tag}-4").name, status="Failed")
        self.callbacks.reset()  # what creating the threads left
        return sorted(active)

    def test_switching_on_runs_every_active_mirror_once_the_save_is_committed(self):
        """While it was off nothing was queued for the emails that arrived, and nothing else would catch up."""
        set_mirroring(False)
        active = self.mirrors("on")
        others = set(frappe.get_all(MIRROR, filters={"status": "Active"}, pluck="name")) - set(active)
        self.switch(True)
        self.enqueue_post.assert_not_called()
        self.commit()
        self.assertEqual(sorted(set(self.queued()) - others), active)
        self.assertEqual(len(self.queued()), len(active) + len(others))

    def test_saving_the_settings_with_the_switch_already_on_queues_nothing(self):
        self.mirrors("same")
        self.switch(True)
        self.commit()
        self.enqueue_post.assert_not_called()

    def test_switching_off_queues_nothing(self):
        self.mirrors("off")
        self.switch(False)
        self.commit()
        self.enqueue_post.assert_not_called()
        self.assertFalse(frappe.db.get_single_value("Slack Settings", "enable_gmail_thread_mirroring"))

    def test_a_failure_does_not_break_saving_the_settings(self):
        set_mirroring(False)
        self.mirrors("broken")
        self.enqueue_post.side_effect = RuntimeError("queue is down")
        self.switch(True)
        self.commit()
        self.assertTrue(frappe.db.get_single_value("Slack Settings", "enable_gmail_thread_mirroring"))
        self.log.assert_called_once()


class TestSchedule(IntegrationTestCase):
    def test_retry_runs_every_ten_minutes(self):
        cron = frappe.get_hooks("scheduler_events")["cron"]
        self.assertIn("frappe_slack_connector.gmail_mirror.job.retry_pending", cron["*/10 * * * *"])
