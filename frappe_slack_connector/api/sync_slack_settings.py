import frappe
from frappe import _
from frappe.model.rename_doc import rename_doc

from frappe_slack_connector.helpers.error import generate_error_log
from frappe_slack_connector.slack.app import SlackIntegration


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

        # Slack users are keyed by email; User Meta links to the User's ID, so map one to the other
        User = frappe.qb.DocType("User")
        UserMeta = frappe.qb.DocType("User Meta")
        slack_emails = list(slack_users)
        rows = (
            frappe.qb.from_(User)
            .left_join(UserMeta)
            .on(UserMeta.user == User.name)
            .select(User.name, User.email, UserMeta.name.as_("user_meta"))
            .where(User.email.isin(slack_emails))
            .run(as_dict=True)
        )
        users_by_email = {row.email.lower(): row.name for row in rows}
        user_meta_map = {row.name: row.user_meta for row in rows if row.user_meta}

        # Check Users in Slack but not in ERPNext
        users_not_found = []
        for email, slack_details in slack_users.items():
            user = users_by_email.get(email.lower())
            try:
                if user in user_meta_map:
                    # Update existing User Meta using set_value (faster than get_doc + save)
                    frappe.db.set_value(
                        "User Meta",
                        user_meta_map[user],
                        {
                            "custom_slack_userid": slack_details["id"],
                            "custom_slack_username": slack_details["name"],
                        },
                        update_modified=True,
                    )
                elif user:
                    user_meta = frappe.get_doc(
                        {
                            "doctype": "User Meta",
                            "user": user,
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
        Employee = frappe.qb.DocType("Employee")
        unset_employees = (
            frappe.qb.from_(Employee)
            .left_join(User)
            .on(User.name == Employee.user_id)
            .select(Employee.employee_name)
            .where(Employee.status == "Active")
            .where(User.email.isnull() | User.email.notin(slack_emails))
            .run(pluck=True)
        )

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

        # Asking Slack took a while. What follows reads and locks rows in a transaction
        # of its own, so that it works on the tables as they are now
        frappe.db.commit()

        # Fetch all existing channels in ONE query
        existing = frappe.db.get_all("Slack Channel", fields=["name", "channel_id"])
        names = {ch["name"] for ch in existing}
        name_of = {ch["channel_id"]: ch["name"] for ch in existing}

        failed = []
        # A channel is known by its id: its name can change in Slack. Channels that have
        # a row come first, so that a rename frees the old name for a channel that took it
        for ch in sorted(channels, key=lambda ch: ch["id"] not in name_of):
            channel_id, channel_name = ch["id"], ch["name"]
            stored_name = name_of.get(channel_id)
            if stored_name == channel_name:
                # skip: nothing changed
                continue
            if not stored_name and channel_name in names:
                # skip: a row of this name belongs to another id (typed in by hand, or of a
                # channel Slack did not list). It is not this job's to hand to another channel
                continue

            # Each channel is kept or undone on its own: one that cannot be stored
            # does not take the others with it
            try:
                _store_slack_channel(channel_id, channel_name, stored_name)
                frappe.db.commit()
            except Exception as e:
                frappe.db.rollback()
                failed.append((f"{channel_name} ({channel_id}): {type(e).__name__}: {e}", e))
                continue

            # Slack's pages are not a snapshot, the same channel can be listed again
            name_of[channel_id] = channel_name
            names.discard(stored_name)

        if failed:
            generate_error_log(
                title="Error syncing Slack channels",
                message="\n".join(["These channels could not be stored:", *(line for line, _ in failed)]),
                # The traceback of the first one: the others most often failed the same way
                exception=failed[0][1],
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


def _store_slack_channel(channel_id: str, channel_name: str, stored_name: str | None) -> None:
    """Rename the row that holds the channel's id, or insert one when no row holds it."""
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
    else:
        frappe.get_doc(
            {
                "doctype": "Slack Channel",
                "channel_id": channel_id,
                "channel_name": channel_name,
            }
        ).insert(ignore_permissions=True)
