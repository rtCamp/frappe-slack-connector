from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from frappe_slack_connector.api.sync_slack_settings import (
    sync_slack_channels,
    sync_slack_channels_job,
    sync_slack_data,
    sync_slack_job,
)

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
    """
    The real queries, against rows on the site. Users get random IDs that
    differ from their emails, as on v17, so a lookup that treats the User ID
    as an email finds nothing. Fixtures are written with ``db_insert`` so no
    controller runs; the class transaction rolls them back.
    """

    NEW_USER = "_t-fsc-sync-new"
    OLD_USER = "_t-fsc-sync-old"
    MISSING_USER = "_t-fsc-sync-missing"
    NEW_EMAIL = "fsc-sync-new@example.com"
    OLD_EMAIL = "fsc-sync-old@example.com"
    MISSING_EMAIL = "fsc-sync-missing@example.com"
    OLD_USER_META = "_T-FSC-SYNC-UM-OLD"
    IN_SLACK = "_T-FSC-SYNC-EMP-IN"
    NOT_IN_SLACK = "_T-FSC-SYNC-EMP-OUT"
    NO_USER = "_T-FSC-SYNC-EMP-NOUSER"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for user, email in (
            (cls.NEW_USER, cls.NEW_EMAIL),
            (cls.OLD_USER, cls.OLD_EMAIL),
            (cls.MISSING_USER, cls.MISSING_EMAIL),
        ):
            frappe.get_doc(
                {"doctype": "User", "name": user, "email": email, "first_name": user, "enabled": 1}
            ).db_insert()
        frappe.get_doc(
            {"doctype": "User Meta", "name": cls.OLD_USER_META, "user": cls.OLD_USER, "custom_slack_userid": "U-OLD"}
        ).db_insert()
        company = frappe.defaults.get_global_default("company")
        for employee, user in ((cls.IN_SLACK, cls.OLD_USER), (cls.NOT_IN_SLACK, cls.MISSING_USER), (cls.NO_USER, None)):
            frappe.get_doc(
                {
                    "doctype": "Employee",
                    "name": employee,
                    "first_name": employee,
                    "employee_name": employee,
                    "user_id": user,
                    "status": "Active",
                    "company": company,
                    "gender": "Other",
                    "date_of_birth": "1990-01-01",
                    "date_of_joining": "2020-01-01",
                }
            ).db_insert()

    def _run(self, slack_users, notify=False):
        mock_slack = MagicMock()
        mock_slack.get_slack_users.return_value = slack_users
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=mock_slack),
            patch(f"{SYNC_MODULE}.frappe.db.commit"),
            patch(f"{SYNC_MODULE}.frappe.msgprint") as mock_msgprint,
            patch(f"{SYNC_MODULE}.generate_error_log") as mock_log,
        ):
            sync_slack_job(notify=notify)
        return mock_msgprint, mock_log

    def _logs(self, mock_log, title):
        return [c for c in mock_log.call_args_list if c.kwargs.get("title") == title]

    def test_inserts_user_meta_for_user_without_existing_row(self):
        """A Slack user whose email matches a User without User Meta gets a new row, linked by the User's ID."""
        self._run({self.NEW_EMAIL: {"id": "U-NEW", "name": "new_user"}})
        row = frappe.db.get_value("User Meta", {"user": self.NEW_USER}, ["custom_slack_userid"], as_dict=True)
        self.assertIsNotNone(row)
        self.assertEqual(row.custom_slack_userid, "U-NEW")

    def test_updates_existing_user_meta_row(self):
        """A Slack user whose User already has User Meta updates that row instead of inserting another."""
        _, mock_log = self._run({self.OLD_EMAIL: {"id": "U-OLD-NEW", "name": "old_user"}})
        self.assertEqual(
            frappe.get_all("User Meta", filters={"user": self.OLD_USER}, pluck="custom_slack_userid"), ["U-OLD-NEW"]
        )
        self.assertFalse(self._logs(mock_log, "Users not found in ERPNext"))

    def test_reports_active_employees_whose_user_email_is_not_in_slack(self):
        """Employees are matched to Slack through their User's email: the one in Slack is not reported, the one whose
        User is missing from Slack and the one without a User are."""
        _, mock_log = self._run({self.OLD_EMAIL: {"id": "U-OLD", "name": "old_user"}})
        logs = self._logs(mock_log, "Employees not found in Slack")
        self.assertEqual(len(logs), 1)
        message = logs[0].kwargs["message"]
        self.assertNotIn(self.IN_SLACK, message)
        self.assertIn(self.NOT_IN_SLACK, message)
        self.assertIn(self.NO_USER, message)

    def test_msgprints_realtime_success_when_notify_true(self):
        """When notify=True, sync_slack_job emits a realtime msgprint after a successful sync."""
        mock_msgprint, _ = self._run({"fsc-sync-nobody@example.com": {"id": "U", "name": "x"}}, notify=True)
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
                # Frappe stores the allowed methods as a list or a tuple, depending on its version.
                self.assertEqual(list(frappe.allowed_http_methods_for_whitelisted_func[fn]), ["POST"])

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
