import frappe
from frappe import _
from frappe.model.rename_doc import rename_doc

from frappe_slack_connector.helpers.error import generate_error_log
from frappe_slack_connector.slack.app import SlackIntegration

CHANNEL_SAVEPOINT = "slack_channel_sync"


@frappe.whitelist(methods=["POST"])
def sync_slack_data():
    """
    Sync the Slack data with the User Meta
    Enqueues the background job to sync
    """
    frappe.has_permission("Slack Settings", "write", throw=True)

    frappe.msgprint(_("Syncing Slack data..."))
    frappe.enqueue(sync_slack_job, queue="long", notify=True)


def sync_slack_job(notify: bool = False):
    """
    Background job to sync the Slack data with the User Meta
    """
    try:
        slack = SlackIntegration()
        slack_users = slack.get_slack_users()

        # Guard against empty slack_users
        if not slack_users:
            if notify:
                frappe.msgprint(_("No Slack users found"), realtime=True, indicator="orange")
            return

        # Batch fetch all existing User Meta records
        existing_user_metas = frappe.get_all(
            "User Meta",
            filters={"user": ["in", list(slack_users.keys())]},
            fields=["name", "user"],
        )
        user_meta_map = {um.user: um.name for um in existing_user_metas}

        # Check Users in Slack but not in ERPNext
        users_not_found = []
        for email, slack_details in slack_users.items():
            try:
                if email in user_meta_map:
                    # Update existing User Meta using set_value (faster than get_doc + save)
                    frappe.db.set_value(
                        "User Meta",
                        user_meta_map[email],
                        {
                            "custom_slack_userid": slack_details["id"],
                            "custom_slack_username": slack_details["name"],
                        },
                        update_modified=True,
                    )
                else:
                    # Create new User Meta - check if user exists first
                    if frappe.db.exists("User", email):
                        user_meta = frappe.get_doc(
                            {
                                "doctype": "User Meta",
                                "user": email,
                                "custom_slack_userid": slack_details["id"],
                                "custom_slack_username": slack_details["name"],
                            }
                        )
                        user_meta.insert(ignore_permissions=True)
                    else:
                        users_not_found.append((email, "User not found in ERPNext"))
            except Exception as e:
                users_not_found.append((email, str(e)))

        # Single commit after all updates
        frappe.db.commit()

        if notify:
            frappe.msgprint(_("Slack data synced successfully"), realtime=True, indicator="green")

        # Check and display employees in ERPNext but not in Slack
        employees = frappe.get_all(
            "Employee",
            filters={"status": "Active"},
            fields=["user_id", "employee_name"],
        )

        unset_employees = [emp.employee_name for emp in employees if slack_users.get(emp.user_id) is None]

        if users_not_found:
            if notify:
                frappe.msgprint(
                    f"Users not found in ERPNext: {', '.join(user[0] for user in users_not_found)}",
                    title="Warning",
                    indicator="orange",
                    realtime=True,
                )
            generate_error_log(
                title="Users not found in ERPNext",
                message="\n".join(user[1] for user in users_not_found),
            )

        if unset_employees:
            generate_error_log(
                title="Employees not found in Slack",
                message=f"Users not found in Slack: {', '.join(unset_employees)}",
                msgprint=notify,
                realtime=notify,
            )

    except Exception as e:
        generate_error_log(
            title="Error syncing Slack data",
            exception=e,
            msgprint=notify,
            realtime=notify,
        )


@frappe.whitelist(methods=["POST"])
def sync_slack_channels():
    """
    Sync Slack channels into Slack Channel doctype
    """
    frappe.has_permission("Slack Settings", "write", throw=True)

    frappe.msgprint(_("Syncing Slack channels..."))
    frappe.enqueue(sync_slack_channels_job, queue="long", notify=True)


def sync_slack_channels_job(notify: bool = False):
    """
    Background job to sync Slack channels into Slack Channel doctype
    """
    try:
        slack = SlackIntegration()
        channels = slack.get_slack_channels()

        if not channels:
            return

        # Fetch all existing channels in ONE query
        existing = frappe.db.get_all("Slack Channel", fields=["name", "channel_id"])
        names = {ch["name"] for ch in existing}
        name_of = {ch["channel_id"]: ch["name"] for ch in existing}

        failed = []
        for ch in channels:
            # One channel that cannot be stored must not undo or stop the others
            frappe.db.savepoint(CHANNEL_SAVEPOINT)
            try:
                _store_slack_channel(ch["id"], ch["name"], name_of.get(ch["id"]), names)
            except Exception as e:
                frappe.db.rollback(save_point=CHANNEL_SAVEPOINT)
                failed.append(f"{ch['name']} ({ch['id']}): {e}")

        frappe.db.commit()

        if failed:
            generate_error_log(
                title="Error syncing Slack channels",
                message="\n".join(["These channels could not be stored:", *failed]),
                msgprint=notify,
                realtime=notify,
            )

        if notify:
            frappe.msgprint(
                _("Synced {0} Slack channels successfully").format(len(channels) - len(failed)),
                realtime=True,
                indicator="green",
            )

    except Exception as e:
        generate_error_log(
            title="Error syncing Slack channels",
            exception=e,
            msgprint=notify,
            realtime=notify,
        )


def _store_slack_channel(channel_id: str, channel_name: str, stored_name: str | None, names: set[str]) -> None:
    """
    Bring the Slack Channel row of one channel in line with Slack. A channel is
    known by its id: its name can change in Slack, and the row is named after it.
    ``stored_name`` is the row that holds the id, ``names`` every row there is.
    """
    if stored_name == channel_name:
        # skip: nothing changed
        return

    if stored_name:
        # Renamed in Slack: the row is renamed, so records that link to it follow.
        # No search rebuild: that is one more queued job for every renamed channel
        rename_doc(
            "Slack Channel",
            stored_name,
            channel_name,
            ignore_permissions=True,
            show_alert=False,
            rebuild_search=False,
        )
        # Another channel may have taken the old name in the same listing
        names.discard(stored_name)
    elif channel_name in names:
        # The row of this name holds something else as its id: Slack has the right one
        frappe.db.set_value("Slack Channel", channel_name, "channel_id", channel_id)
    else:
        frappe.get_doc(
            {
                "doctype": "Slack Channel",
                "channel_id": channel_id,
                "channel_name": channel_name,
            }
        ).insert(ignore_permissions=True)
