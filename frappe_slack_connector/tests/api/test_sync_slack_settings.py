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


class TestSyncSlackChannelsRows(IntegrationTestCase):
    """What a sync leaves in the Slack Channel table, given what Slack reports."""

    LOG_TITLE = "Slack: Error syncing Slack channels"
    KEPT = "fsc_sync_kept"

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

    def sync(self, *channels: tuple[str, str], notify: bool = False) -> list[str]:
        """
        Run the job on what Slack lists and return what a user was shown.

        The job commits and rolls back for real, which a test must not do to the
        site: here a commit only marks a point in the test's transaction, and a
        rollback goes back to the last mark. What the job keeps and what it
        undoes is then the same as on a live site.
        """
        slack = MagicMock()
        slack.get_slack_channels.return_value = [{"id": i, "name": n} for i, n in channels]
        real_rollback, real_msgprint = frappe.db.rollback, frappe.msgprint

        def commit():
            frappe.db.savepoint(self.KEPT)

        def rollback(*, save_point=None, chain=False):
            real_rollback(save_point=save_point or self.KEPT)

        def msgprint(*args, **kwargs):
            # A message for a browser stays here; frappe.throw must still raise
            if not (kwargs.get("realtime") or kwargs.get("alert")):
                return real_msgprint(*args, **kwargs)

        frappe.db.savepoint(self.KEPT)
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", return_value=slack),
            patch.object(frappe.db, "commit", side_effect=commit),
            patch.object(frappe.db, "rollback", side_effect=rollback),
            patch(f"{SYNC_MODULE}.frappe.msgprint", side_effect=msgprint) as shown,
            patch(f"{SYNC_MODULE}.frappe.enqueue") as enqueue,
        ):
            sync_slack_channels_job(notify=notify)
        # A rename must not queue a search rebuild for every channel
        enqueue.assert_not_called()
        return [
            f"{c.kwargs.get('indicator')}: {c.args[0] if c.args else c.kwargs.get('msg')}"
            for c in shown.call_args_list
            if c.kwargs.get("realtime") or c.kwargs.get("alert")
        ]

    def test_channel_renamed_in_slack_keeps_its_row_under_the_new_name(self):
        self.row("fsc-sync-old", "C0FSCSYNC01")
        shown = self.sync(("C0FSCSYNC01", "fsc-sync-new"), ("C0FSCSYNC02", "fsc-sync-later"))
        self.assertEqual(
            self.stored(),
            {
                "C0FSCSYNC01": ("fsc-sync-new", "fsc-sync-new"),
                # The channels after it in the list are still synced
                "C0FSCSYNC02": ("fsc-sync-later", "fsc-sync-later"),
            },
        )
        self.assertEqual(self.new_errors(), [])
        # Run by the scheduler, the job tells nobody anything
        self.assertEqual(shown, [])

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
        """Whichever of the two Slack lists first: the row stays with its channel id."""
        listings = {
            "renamed first": (("C0FSCSYNC13", "fsc-sync-moved-on"), ("C0FSCSYNC14", "fsc-sync-reused")),
            "newcomer first": (("C0FSCSYNC14", "fsc-sync-reused"), ("C0FSCSYNC13", "fsc-sync-moved-on")),
        }
        for order, listing in listings.items():
            with self.subTest(order):
                self.row("fsc-sync-reused", "C0FSCSYNC13")
                self.sync(*listing)
                self.assertEqual(
                    self.stored(),
                    {
                        "C0FSCSYNC13": ("fsc-sync-moved-on", "fsc-sync-moved-on"),
                        "C0FSCSYNC14": ("fsc-sync-reused", "fsc-sync-reused"),
                    },
                )
                self.assertEqual(self.new_errors(), [])
                frappe.db.rollback()

    def test_row_of_that_name_with_another_id_is_left_alone(self):
        """A row typed in by hand, or of a channel Slack no longer lists: not the job's to hand to another channel."""
        self.row("fsc-sync-typed", "fsc-sync-typed")
        self.sync(("C0FSCSYNC04", "fsc-sync-typed"), ("C0FSCSYNC16", "fsc-sync-next"))
        self.assertEqual(
            self.stored(),
            {
                "fsc-sync-typed": ("fsc-sync-typed", "fsc-sync-typed"),
                # The channels after it are still stored
                "C0FSCSYNC16": ("fsc-sync-next", "fsc-sync-next"),
            },
        )
        self.assertEqual(self.new_errors(), [])

    def test_channel_listed_twice_is_stored_once(self):
        """Slack's pages are not a snapshot: a channel can come back on a later page."""
        self.row("fsc-sync-twice-old", "C0FSCSYNC17")
        self.sync(
            ("C0FSCSYNC15", "fsc-sync-twice"),
            ("C0FSCSYNC17", "fsc-sync-twice-renamed"),
            ("C0FSCSYNC15", "fsc-sync-twice"),
            ("C0FSCSYNC17", "fsc-sync-twice-renamed"),
        )
        self.assertEqual(
            self.stored(),
            {
                "C0FSCSYNC15": ("fsc-sync-twice", "fsc-sync-twice"),
                "C0FSCSYNC17": ("fsc-sync-twice-renamed", "fsc-sync-twice-renamed"),
            },
        )
        self.assertEqual(self.new_errors(), [])

    def test_rename_onto_a_name_another_row_holds_is_reported_and_the_rest_goes_on(self):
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
        summary, _, trace = errors[0].partition("\nException:\n")
        lines = summary.split("\n")
        self.assertEqual(lines[0], "These channels could not be stored:")
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[1], r"^fsc-sync-taken \(C0FSCSYNC05\): [A-Za-z]+Error: .*fsc-sync-taken")
        # Where it went wrong, for whoever reads the log
        self.assertIn("Traceback", trace)
        self.assertIn("rename_doc", trace)

    def test_channel_that_fails_half_way_is_undone_alone(self):
        """What was stored before it stays, what it wrote itself goes, and the channels after it are stored."""
        self.row("fsc-sync-first", "C0FSCSYNC20")
        self.row("fsc-sync-half", "C0FSCSYNC21")
        # A row whose channel name was edited by hand: renaming another row to that name
        # gets as far as the new record name, then fails on the name field
        other = self.row("fsc-sync-other", "C0FSCSYNC22")
        frappe.db.set_value("Slack Channel", other.name, "channel_name", "fsc-sync-wanted")
        self.sync(
            ("C0FSCSYNC20", "fsc-sync-first-renamed"),
            ("C0FSCSYNC21", "fsc-sync-wanted"),
            ("C0FSCSYNC22", "fsc-sync-other"),
            ("C0FSCSYNC23", "fsc-sync-after"),
        )
        self.assertEqual(
            self.stored(),
            {
                "C0FSCSYNC20": ("fsc-sync-first-renamed", "fsc-sync-first-renamed"),
                "C0FSCSYNC21": ("fsc-sync-half", "fsc-sync-half"),
                "C0FSCSYNC22": ("fsc-sync-other", "fsc-sync-wanted"),
                "C0FSCSYNC23": ("fsc-sync-after", "fsc-sync-after"),
            },
        )
        errors = self.new_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("\nfsc-sync-wanted (C0FSCSYNC21): ", errors[0])

    def test_settings_that_cannot_be_used_are_logged_and_not_raised(self):
        with (
            patch(f"{SYNC_MODULE}.SlackIntegration", side_effect=RuntimeError("fsc: no bot token")),
            patch(f"{SYNC_MODULE}.frappe.msgprint") as msgprint,
        ):
            sync_slack_channels_job()
        # Run by the scheduler, there is nobody to show it to
        msgprint.assert_not_called()
        errors = self.new_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("fsc: no bot token", errors[0])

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
        shown = self.sync(
            ("C0FSCSYNC09", "fsc-sync-taken"),
            ("C0FSCSYNC11", "fsc-sync-fresh"),
            ("C0FSCSYNC12", "fsc-sync-fresh-too"),
            notify=True,
        )
        self.assertEqual([m for m in shown if m.startswith("green")], ["green: Synced 2 Slack channels successfully"])
        self.assertEqual(len([m for m in shown if m.startswith("red")]), 1)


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
