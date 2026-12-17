<div align="center">
<img src="logo.png" height="128" alt="Frappe HR Logo">
<h2>Frappe Slack Connector</h2>
   Frappe app that integrates the Leave Management module with Slack.
</div>
<br>
<div align="center">
<img src="app-feat.png" style="width:80%" alt="Frappe HR Logo">
</div>

## Key Features

- **Apply for Leave**: Use a custom Slack command to apply for leave. For example:
   ```
   /apply-leave
   ```
   This will open up a modal that you can use to submit your leave details.

- **Leave Approval/ Rejection**: Leave approvers will receive a Slack notification with options to either Approve or Reject the leave directly from Slack.

- **Daily Leave Reminders**: Every working day at the specified time, a Slack message will list all employees currently on leave.

- **Birthday and Work Anniversary Announcements**: Every day at the specified time, a Slack message congratulates the employees whose birthday or work anniversary is today. The message text comes from an **Email Template** (with *Use HTML* on, the Jinja in *Response (HTML)*) linked from Slack Settings; with nothing linked a built-in message is used.

- **Gmail Thread Mirroring**: Send an email thread from the [Frappe Gmail Thread](https://github.com/rtCamp/frappe-gmail-thread) app to a Slack channel from its form. The thread appears as one Slack thread, one reply per email, and new emails are added as they sync. Needs that app installed, **Enable Gmail Thread Mirroring** switched on in Slack Settings, and the bot invited to the channel. A client outside the ERP, such as a Gmail add-on, can find the thread for an open email with `frappe_slack_connector.gmail_mirror.api.find_thread` (Gmail thread id, plus the Message-IDs of its emails for a thread imported from someone else's mailbox) and then call `start`, `stop` and `retry` from the same module. The mirror in the answer carries a link to its Slack thread (`permalink`) once the first message has been posted.

## Prerequisite

Before you begin, make sure you have following apps installed on your site:

- [ERPNext](https://github.com/frappe/erpnext)
- [Frappe HR](https://github.com/frappe/hrms)

## Installation

Run the following command to install the app.

```bash
bench get-app https://github.com/rtCamp/frappe-slack-connector
bench --site [site-name] install-app frappe_slack_connector
bench --site [site-name] migrate
bench restart
```

For local development, check out our dev-tool for seamlessly building Frappe apps: [frappe-manager](https://github.com/rtCamp/Frappe-Manager)  
NOTE: If using `frappe-manager`, you might require to `fm restart` to provision the worker queues.

## Slack Setup
Visit the detailed [Slack setup guide](https://github.com/rtCamp/frappe-slack-connector/wiki/Getting-Started) on wiki.

## Documentation

Please refer to our [Wiki](https://github.com/rtCamp/frappe-slack-connector/wiki) for details.

## Contribution Guide

Please read [CONTRIBUTING.md](./CONTRIBUTING.md) for details.

## License

This project is licensed under the [AGPLv3 License](./LICENSE).
