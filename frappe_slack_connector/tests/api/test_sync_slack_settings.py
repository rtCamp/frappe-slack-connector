from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from frappe_slack_connector.api.sync_slack_settings import (
    sync_slack_channels,
    sync_slack_channels_job,
    sync_slack_data,
    sync_slack_job,
)
from frappe_slack_connector.tests import TEST_USER, as_user, make_test_user

SYNC_MODULE = "frappe_slack_connector.api.sync_slack_settings"


class TestSyncSlackData(IntegrationTestCase):
    def test_enqueues_sync_slack_job_with_notify_true(self):
        """sync_slack_data enqueues sync_slack_job on the long queue with notify=True."""
        with (
            patch(f"{SYNC_MODULE}.frappe.enqueue") as mock_enqueue,
            patch(f"{SYNC_MODULE}.frappe.msgprint"),
        ):
            sync_slack_data()
        mock_enqueue.assert_called_once()
        args = mock_enqueue.call_args.args
        kwargs = mock_enqueue.call_args.kwargs
        self.assertIs(args[0], sync_slack_job)
        self.assertEqual(kwargs["queue"], "long")
        self.assertTrue(kwargs["notify"])


class TestSyncSlackJob(IntegrationTestCase):
    def test_inserts_user_meta_for_user_without_existing_row(self):
        """sync_slack_job inserts a new User Meta row when the email matches a frappe User but no User Meta exists yet."""
        mock_slack = MagicMock()
        mock_slack.get_slack_users.return_value = {
            "new@x.com": {"id": "U-NEW", "name": "new_user"},
        }
        mock_new_doc = MagicMock()
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=mock_slack),
            patch(f"{SYNC_MODULE}.frappe.get_all", return_value=[]),
            patch(
                f"{SYNC_MODULE}.frappe.db.exists",
                side_effect=lambda dt, key: dt == "User" and key == "new@x.com",
            ),
            patch(f"{SYNC_MODULE}.frappe.get_doc", return_value=mock_new_doc) as mock_get_doc,
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint"),
        ):
            sync_slack_job(notify=False)
        # Verify the new-doc dict shape for User Meta insert.
        insert_calls = [c for c in mock_get_doc.call_args_list if c.args[0].get("doctype") == "User Meta"]
        self.assertEqual(len(insert_calls), 1)
        doc_data = insert_calls[0].args[0]
        self.assertEqual(doc_data["user"], "new@x.com")
        self.assertEqual(doc_data["custom_slack_userid"], "U-NEW")
        mock_new_doc.insert.assert_called_once_with(ignore_permissions=True)

    def test_updates_existing_user_meta_row_via_db_set_value(self):
        """When User Meta already exists for the email, sync_slack_job updates it via db.set_value (no insert)."""
        mock_slack = MagicMock()
        mock_slack.get_slack_users.return_value = {
            "old@x.com": {"id": "U-OLD-NEW", "name": "old_user"},
        }
        existing_user_metas = [frappe._dict({"name": "UM-001", "user": "old@x.com"})]

        # sync_slack_job calls frappe.get_all twice (User Meta + Employee). Route by doctype
        # so the Employee branch sees an empty list and doesn't fall into the error-handling path.
        def get_all_router(doctype, *args, **kwargs):
            if doctype == "User Meta":
                return existing_user_metas
            if doctype == "Employee":
                return [frappe._dict({"user_id": "old@x.com", "employee_name": "Old"})]
            return []

        mock_new_doc = MagicMock()
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=mock_slack),
            patch(f"{SYNC_MODULE}.frappe.get_all", side_effect=get_all_router),
            patch(f"{SYNC_MODULE}.frappe.db.set_value") as mock_set_value,
            patch(f"{SYNC_MODULE}.frappe.get_doc", return_value=mock_new_doc),
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint"),
            patch(f"{SYNC_MODULE}.generate_error_log") as mock_log,
        ):
            sync_slack_job(notify=False)
        mock_set_value.assert_called_once()
        # Update path was taken; the User Meta insert helper on mock_new_doc was not invoked.
        mock_new_doc.insert.assert_not_called()
        # And the error-handling path was not triggered.
        mock_log.assert_not_called()

    def test_msgprints_realtime_success_when_notify_true(self):
        """When notify=True, sync_slack_job emits a realtime msgprint after a successful sync."""
        mock_slack = MagicMock()
        mock_slack.get_slack_users.return_value = {
            "x@y.com": {"id": "U", "name": "x"},
        }
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=mock_slack),
            patch(f"{SYNC_MODULE}.frappe.get_all", return_value=[]),
            patch(f"{SYNC_MODULE}.frappe.db.exists", return_value=False),
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint") as mock_msgprint,
        ):
            sync_slack_job(notify=True)
        # At least one realtime success msgprint should have fired.
        realtime_calls = [
            c for c in mock_msgprint.call_args_list if c.kwargs.get("realtime") and c.kwargs.get("indicator") == "green"
        ]
        self.assertTrue(realtime_calls, "expected at least one realtime success msgprint")


class TestSyncSlackChannels(IntegrationTestCase):
    def test_enqueues_sync_slack_channels_job_with_notify_true(self):
        """sync_slack_channels enqueues sync_slack_channels_job on the long queue with notify=True."""
        with (
            patch(f"{SYNC_MODULE}.frappe.enqueue") as mock_enqueue,
            patch(f"{SYNC_MODULE}.frappe.msgprint"),
        ):
            sync_slack_channels()
        args = mock_enqueue.call_args.args
        kwargs = mock_enqueue.call_args.kwargs
        self.assertIs(args[0], sync_slack_channels_job)
        self.assertEqual(kwargs["queue"], "long")
        self.assertTrue(kwargs["notify"])


class TestSyncSlackChannelsJob(IntegrationTestCase):
    def test_inserts_slack_channel_row_for_new_channel(self):
        """sync_slack_channels_job inserts a new Slack Channel doc for every channel not already in the doctype."""
        mock_slack = MagicMock()
        mock_slack.get_slack_channels.return_value = [
            {"id": "C-NEW", "name": "new-channel"},
        ]
        mock_new_doc = MagicMock()
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=mock_slack),
            patch(f"{SYNC_MODULE}.frappe.db.get_all", return_value=[]),
            patch(f"{SYNC_MODULE}.frappe.get_doc", return_value=mock_new_doc) as mock_get_doc,
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint"),
        ):
            sync_slack_channels_job(notify=False)
        mock_get_doc.assert_called_once()
        doc_data = mock_get_doc.call_args.args[0]
        self.assertEqual(doc_data["doctype"], "Slack Channel")
        self.assertEqual(doc_data["channel_id"], "C-NEW")
        self.assertEqual(doc_data["channel_name"], "new-channel")
        mock_new_doc.insert.assert_called_once_with(ignore_permissions=True)

    def test_msgprints_realtime_success_with_channel_count_when_notify_true(self):
        """When notify=True, sync_slack_channels_job emits a realtime msgprint reporting the synced channel count."""
        mock_slack = MagicMock()
        mock_slack.get_slack_channels.return_value = [
            {"id": "C-1", "name": "one"},
            {"id": "C-2", "name": "two"},
        ]
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=mock_slack),
            patch(f"{SYNC_MODULE}.frappe.db.get_all", return_value=[]),
            patch(f"{SYNC_MODULE}.frappe.get_doc", return_value=MagicMock()),
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint") as mock_msgprint,
        ):
            sync_slack_channels_job(notify=True)
        success_calls = [
            c for c in mock_msgprint.call_args_list if c.kwargs.get("realtime") and c.kwargs.get("indicator") == "green"
        ]
        self.assertEqual(len(success_calls), 1)


class TestSyncSlackChannelsRows(IntegrationTestCase):
    """What a sync leaves in the Slack Channel table, given what Slack reports."""

    LOG_TITLE = "Slack: Error syncing Slack channels"

    def setUp(self):
        self.addCleanup(frappe.db.rollback)
        self.errors_before = self.errors()

    def errors(self) -> list[str]:
        return frappe.get_all("Error Log", filters={"method": self.LOG_TITLE}, pluck="error", order_by="creation")

    def new_errors(self) -> list[str]:
        return self.errors()[len(self.errors_before) :]

    def row(self, channel_name: str, channel_id: str):
        return frappe.get_doc(
            {"doctype": "Slack Channel", "channel_id": channel_id, "channel_name": channel_name}
        ).insert(ignore_permissions=True)

    def stored(self) -> dict[str, tuple[str, str]]:
        """This test's rows: channel id -> (record name, channel name)."""
        rows = frappe.get_all(
            "Slack Channel",
            filters={"name": ["like", "fsc-sync-%"]},
            fields=["name", "channel_id", "channel_name"],
        )
        return {r.channel_id: (r.name, r.channel_name) for r in rows}

    def sync(self, *channels: tuple[str, str]) -> None:
        """Run the job the way the scheduler does: nobody is told anything, and no other job is queued."""
        slack = MagicMock()
        slack.get_slack_channels.return_value = [{"id": i, "name": n} for i, n in channels]
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=slack),
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint") as msgprint,
            patch(f"{SYNC_MODULE}.frappe.enqueue") as enqueue,
        ):
            sync_slack_channels_job()
        msgprint.assert_not_called()
        enqueue.assert_not_called()

    def test_channel_renamed_in_slack_keeps_its_row_under_the_new_name(self):
        self.row("fsc-sync-old", "C0FSCSYNC01")
        self.sync(("C0FSCSYNC01", "fsc-sync-new"), ("C0FSCSYNC02", "fsc-sync-later"))
        self.assertEqual(
            self.stored(),
            {
                "C0FSCSYNC01": ("fsc-sync-new", "fsc-sync-new"),
                # The channels after it in the list are still synced
                "C0FSCSYNC02": ("fsc-sync-later", "fsc-sync-later"),
            },
        )
        self.assertEqual(self.new_errors(), [])

    def test_record_that_points_at_a_renamed_channel_follows_it(self):
        self.row("fsc-sync-linked", "C0FSCSYNC03")
        todo = frappe.get_doc(
            {
                "doctype": "ToDo",
                "description": "fsc sync",
                "reference_type": "Slack Channel",
                "reference_name": "fsc-sync-linked",
            }
        ).insert(ignore_permissions=True)
        # Whoever started the sync, and whatever they may do to Slack Channel rows themselves
        make_test_user(TEST_USER)
        with as_user(TEST_USER):
            self.assertFalse(frappe.has_permission("Slack Channel", "write"))
            self.sync(("C0FSCSYNC03", "fsc-sync-relinked"))
        self.assertEqual(frappe.db.get_value("ToDo", todo.name, "reference_name"), "fsc-sync-relinked")
        self.assertEqual(self.new_errors(), [])

    def test_channel_that_takes_the_old_name_of_a_renamed_one_gets_its_own_row(self):
        self.row("fsc-sync-reused", "C0FSCSYNC13")
        self.sync(("C0FSCSYNC13", "fsc-sync-moved-on"), ("C0FSCSYNC14", "fsc-sync-reused"))
        self.assertEqual(
            self.stored(),
            {
                "C0FSCSYNC13": ("fsc-sync-moved-on", "fsc-sync-moved-on"),
                "C0FSCSYNC14": ("fsc-sync-reused", "fsc-sync-reused"),
            },
        )
        self.assertEqual(self.new_errors(), [])

    def test_row_holding_another_id_gets_the_id_slack_reports(self):
        """A row can be typed in by hand with the name in both fields."""
        self.row("fsc-sync-typed", "fsc-sync-typed")
        self.sync(("C0FSCSYNC04", "fsc-sync-typed"))
        self.assertEqual(self.stored(), {"C0FSCSYNC04": ("fsc-sync-typed", "fsc-sync-typed")})
        self.assertEqual(self.new_errors(), [])

    def test_channel_that_cannot_be_stored_does_not_stop_the_others(self):
        """A rename onto the name of a row Slack no longer lists is refused; it is reported, and the run goes on."""
        self.row("fsc-sync-moving", "C0FSCSYNC05")
        self.row("fsc-sync-taken", "C0FSCSYNC06")
        self.sync(("C0FSCSYNC05", "fsc-sync-taken"), ("C0FSCSYNC07", "fsc-sync-fresh"))
        self.assertEqual(
            self.stored(),
            {
                "C0FSCSYNC05": ("fsc-sync-moving", "fsc-sync-moving"),
                "C0FSCSYNC06": ("fsc-sync-taken", "fsc-sync-taken"),
                "C0FSCSYNC07": ("fsc-sync-fresh", "fsc-sync-fresh"),
            },
        )
        errors = self.new_errors()
        self.assertEqual(len(errors), 1)
        lines = errors[0].split("\n")
        self.assertEqual(lines[0], "These channels could not be stored:")
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[1], r"^fsc-sync-taken \(C0FSCSYNC05\): .*fsc-sync-taken")

    def test_slack_that_cannot_be_asked_is_logged_and_not_raised(self):
        slack = MagicMock()
        slack.get_slack_channels.side_effect = RuntimeError("fsc: no answer from Slack")
        with patch(f"{SYNC_MODULE}.SlackIntegration", return_value=slack):
            sync_slack_channels_job()
        errors = self.new_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("fsc: no answer from Slack", errors[0])

    def test_nothing_is_written_when_slack_reports_what_is_stored(self):
        row = self.row("fsc-sync-same", "C0FSCSYNC08")
        frappe.db.set_value("Slack Channel", row.name, "modified", "2026-01-05 10:00:00", update_modified=False)
        self.sync(("C0FSCSYNC08", "fsc-sync-same"))
        self.assertEqual(self.stored(), {"C0FSCSYNC08": ("fsc-sync-same", "fsc-sync-same")})
        self.assertEqual(str(frappe.db.get_value("Slack Channel", row.name, "modified")), "2026-01-05 10:00:00")
        self.assertEqual(self.new_errors(), [])

    def test_user_who_asked_for_the_sync_is_told_how_many_were_stored(self):
        self.row("fsc-sync-moving", "C0FSCSYNC09")
        self.row("fsc-sync-taken", "C0FSCSYNC10")
        slack = MagicMock()
        slack.get_slack_channels.return_value = [
            {"id": "C0FSCSYNC09", "name": "fsc-sync-taken"},
            {"id": "C0FSCSYNC11", "name": "fsc-sync-fresh"},
            {"id": "C0FSCSYNC12", "name": "fsc-sync-fresh-too"},
        ]
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=slack),
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint") as msgprint,
        ):
            sync_slack_channels_job(notify=True)
        done = [c.args[0] for c in msgprint.call_args_list if c.kwargs.get("indicator") == "green"]
        self.assertEqual(done, ["Synced 2 Slack channels successfully"])


class TestSyncEndpointsHttpMethod(IntegrationTestCase):
    """The sync endpoints enqueue background jobs, which escape the rollback
    Frappe applies to GET requests, so they must only be reachable via POST.
    `frappe.handler.is_valid_http_method` is the check the request handler
    runs before calling a whitelisted function; exercise it against the real
    registry rather than calling the functions directly."""

    ENDPOINTS = (sync_slack_data, sync_slack_channels)

    def _with_request_method(self, method):
        return patch.object(frappe.local, "request", MagicMock(method=method), create=True)

    def test_endpoints_are_registered_as_post_only(self):
        """Both sync endpoints declare methods=["POST"] on @frappe.whitelist."""
        for fn in self.ENDPOINTS:
            with self.subTest(fn=fn.__name__):
                self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[fn], ["POST"])

    def test_get_is_rejected_before_any_job_is_enqueued(self):
        """A GET request fails the handler's HTTP-method check with PermissionError."""
        from frappe.handler import is_valid_http_method

        for fn in self.ENDPOINTS:
            with (
                self.subTest(fn=fn.__name__),
                self._with_request_method("GET"),
                patch(f"{SYNC_MODULE}.frappe.enqueue") as mock_enqueue,
                self.assertRaises(frappe.PermissionError),
            ):
                is_valid_http_method(fn)
            mock_enqueue.assert_not_called()

    def test_post_passes_the_check_and_enqueues(self):
        """A POST request passes the handler's HTTP-method check and the endpoint enqueues its job."""
        from frappe.handler import is_valid_http_method

        for fn, job in ((sync_slack_data, sync_slack_job), (sync_slack_channels, sync_slack_channels_job)):
            with (
                self.subTest(fn=fn.__name__),
                self._with_request_method("POST"),
                patch(f"{SYNC_MODULE}.frappe.enqueue") as mock_enqueue,
                patch(f"{SYNC_MODULE}.frappe.msgprint"),
            ):
                is_valid_http_method(fn)
                fn()
            mock_enqueue.assert_called_once()
            self.assertIs(mock_enqueue.call_args.args[0], job)
