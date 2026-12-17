/*
 * Slack Thread Mirror form: the mirrored Gmail Thread opens with a click.
 * The field stays plain text, not a Link, so that this app does not depend
 * on the Frappe Gmail Thread app. The server says on load whether this user
 * can open the thread; when not, the name is shown as text.
 */

frappe.ui.form.on("Slack Thread Mirror", {
  refresh: function (frm) {
    const field = frm.fields_dict.gmail_thread;
    const thread = frm.doc.gmail_thread;
    const can_open =
      frm.doc.__onload &&
      frm.doc.__onload.can_open_gmail_thread &&
      // Desk has a route to the form only for a DocType it lists as readable
      frappe.model.can_read("Gmail Thread");
    if (!thread || !field || !field.disp_area || !can_open) {
      return;
    }
    $(field.disp_area).html(
      frappe.utils.get_form_link(
        "Gmail Thread",
        thread,
        true,
        // Older Frappe versions put the link text into the page as given
        frappe.utils.escape_html(thread),
      ),
    );
  },
});
