from unittest.mock import patch

import frappe
import frappe.share
from frappe.desk.form.load import getdoc
from frappe.tests import IntegrationTestCase

from frappe_slack_connector.gmail_mirror import MIRROR
from frappe_slack_connector.tests import TEST_USER, as_user, make_test_user
from frappe_slack_connector.tests.gmail_mirror import make_test_mirror, make_test_thread, requires_gmail_thread

CONTROLLER = "frappe_slack_connector.frappe_slack_connector.doctype.slack_thread_mirror.slack_thread_mirror"
FLAG = "can_open_gmail_thread"


@requires_gmail_thread
class TestMirrorFormThreadLink(IntegrationTestCase):
    """The mirror form links to its email thread only for someone who can open that thread."""

    def setUp(self):
        # Only a System Manager reads a mirror, so that is who the form answers
        self.user = make_test_user(TEST_USER)
        self.user.add_roles("System Manager")

    def answer_for(self, mirror) -> bool:
        """What the form is told when the mirror is loaded by the current user."""
        doc = frappe.get_doc(MIRROR, mirror.name)
        doc.run_method("onload")
        return doc.get_onload(FLAG)

    def test_form_load_carries_the_answer(self):
        thread = make_test_thread("fsc-form-load")
        mirror = make_test_mirror(thread.name)
        getdoc(MIRROR, mirror.name)
        loaded = frappe.response.docs[-1]
        self.assertEqual((loaded.doctype, loaded.name), (MIRROR, mirror.name))
        self.assertIs(loaded.get_onload(FLAG), True)

    def test_someone_on_the_thread_may_open_it(self):
        thread = make_test_thread("fsc-form-involved", involved_users=[{"account": TEST_USER}])
        mirror = make_test_mirror(thread.name)
        with as_user(TEST_USER):
            self.assertIs(self.answer_for(mirror), True)

    def test_someone_who_reads_the_linked_record_may_open_it(self):
        """The Gmail Thread app lets in a reader of the record the thread is linked to."""
        todo = frappe.get_doc({"doctype": "ToDo", "description": "fsc form link"}).insert()
        thread = make_test_thread("fsc-form-linked", reference_doctype="ToDo", reference_name=todo.name)
        mirror = make_test_mirror(thread.name)
        with as_user(TEST_USER):
            self.assertIs(self.answer_for(mirror), True)

    def test_someone_the_thread_is_shared_with_may_open_it(self):
        thread = make_test_thread("fsc-form-shared")
        frappe.share.add("Gmail Thread", thread.name, TEST_USER, read=1)
        mirror = make_test_mirror(thread.name)
        with as_user(TEST_USER):
            self.assertIs(self.answer_for(mirror), True)

    def test_someone_with_the_role_but_not_on_the_thread_may_not(self):
        """The Gmail Thread app decides per thread; holding a role that reads the DocType is not enough."""
        thread = make_test_thread("fsc-form-outsider")
        mirror = make_test_mirror(thread.name)
        with as_user(TEST_USER):
            self.assertTrue(frappe.has_permission("Gmail Thread", "read"))
            self.assertIs(self.answer_for(mirror), False)

    def test_thread_that_was_deleted_cannot_be_opened(self):
        thread = make_test_thread("fsc-form-deleted")
        mirror = make_test_mirror(thread.name)
        frappe.delete_doc("Gmail Thread", thread.name, force=True, ignore_permissions=True)
        frappe.clear_messages()
        self.assertIs(self.answer_for(mirror), False)
        self.assertEqual(frappe.get_message_log(), [])

    def test_thread_linked_to_a_record_that_is_gone_cannot_be_opened(self):
        """The Gmail Thread app asks the linked record for permission; a missing one must not break the form."""
        thread = make_test_thread("fsc-form-dangling")
        frappe.db.set_value(
            "Gmail Thread", thread.name, {"reference_doctype": "ToDo", "reference_name": "fsc-no-such-todo"}
        )
        mirror = make_test_mirror(thread.name)
        frappe.clear_messages()
        frappe.msgprint("said before the form asked")
        with as_user(TEST_USER):
            self.assertIs(self.answer_for(mirror), False)
        # Only the complaint about the missing record is taken back
        self.assertEqual([m["message"] for m in frappe.get_message_log()], ["said before the form asked"])

    def test_without_the_gmail_app_nothing_can_be_opened(self):
        thread = make_test_thread("fsc-form-no-app")
        mirror = make_test_mirror(thread.name)
        with (
            patch(f"{CONTROLLER}.is_gmail_thread_installed", return_value=False),
            patch(f"{CONTROLLER}.frappe.has_permission") as has_permission,
        ):
            self.assertIs(self.answer_for(mirror), False)
        # The Gmail Thread DocType is not there to be asked about
        has_permission.assert_not_called()
