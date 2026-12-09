# Copyright (c) 2026, rtCamp and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from frappe_slack_connector.gmail_mirror import is_gmail_thread_installed


class SlackThreadMirror(Document):
    def onload(self):
        # The form links to the email thread only for someone who can open it
        self.set_onload("can_open_gmail_thread", self.can_open_gmail_thread())

    def can_open_gmail_thread(self) -> bool:
        """Whether the current user may read the mirrored Gmail Thread, which that app decides per thread."""
        # A thread that was deleted is asked about first: Administrator is allowed without a look at it
        if not is_gmail_thread_installed() or not frappe.db.exists("Gmail Thread", self.gmail_thread):
            return False
        try:
            return bool(frappe.has_permission("Gmail Thread", "read", doc=self.gmail_thread))
        except frappe.DoesNotExistError:
            # The record the thread is linked to is gone, and the Gmail Thread app asks
            # that record: nothing to open
            frappe.clear_last_message()
            return False
