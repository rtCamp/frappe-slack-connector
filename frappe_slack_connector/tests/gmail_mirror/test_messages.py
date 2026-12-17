import json

import frappe
from frappe.tests import IntegrationTestCase

from frappe_slack_connector.gmail_mirror.messages import (
    BODY_LIMIT,
    HEADER_LIMIT,
    WORD_BACKOFF,
    parent_blocks,
    parent_text,
    reply_blocks,
    reply_text,
    resumed_blocks,
    sorted_emails,
    stopped_blocks,
)

# The default test email is 30 minutes older than this
NOW = frappe.utils.get_datetime("2026-01-05 10:30:00")


def _email(**fields):
    base = dict(
        name="m1",
        parent="t1",
        idx=1,
        sender="ann@example.com",
        sender_full_name="Ann Lee",
        recipients="bob@example.com",
        plain_content="Hello there",
        date_and_time="2026-01-05 10:00:00",
        attachments_data=None,
    )
    return frappe._dict(base | fields)


def _thread(emails=None, **fields):
    base = dict(
        name="t1",
        subject_of_first_mail="Quarterly plan",
        reference_doctype=None,
        reference_name=None,
        emails=emails if emails is not None else [_email()],
    )
    return frappe._dict(base | fields)


def _objects(blocks):
    """Every text object of the blocks: section and header texts, context elements."""
    for block in blocks:
        for obj in [block.get("text"), *block.get("elements", [])]:
            if obj:
                yield obj


def _texts(blocks, kind):
    return [obj["text"] for obj in _objects(blocks) if obj.get("type") == kind]


class TestParentBlocks(IntegrationTestCase):
    def test_subject_participants_and_link(self):
        blocks = parent_blocks(_thread())
        self.assertEqual(blocks[0]["type"], "header")
        self.assertEqual(blocks[0]["text"]["text"], "Quarterly plan")
        self.assertIn("Participants: ann@example.com, bob@example.com", _texts(blocks, "plain_text"))
        self.assertIn("|Open thread in ERP>", _texts(blocks, "mrkdwn")[0])

    def test_empty_and_long_subject(self):
        self.assertEqual(parent_blocks(_thread(subject_of_first_mail="  "))[0]["text"]["text"], "(no subject)")
        self.assertEqual(len(parent_blocks(_thread(subject_of_first_mail="x" * 400))[0]["text"]["text"]), HEADER_LIMIT)

    def test_participants_are_capped(self):
        emails = [_email(name=f"m{i}", sender=f"p{i}@example.com", recipients="") for i in range(25)]
        texts = _texts(parent_blocks(_thread(emails=emails)), "plain_text")
        participants = next(t for t in texts if t.startswith("Participants"))
        self.assertTrue(participants.endswith(" and 15 more"))

    def test_thread_without_emails(self):
        self.assertIn("Participants: unknown", _texts(parent_blocks(_thread(emails=[])), "plain_text"))

    def test_linked_record_gets_a_link(self):
        blocks = parent_blocks(_thread(reference_doctype="ToDo", reference_name="TD-1"))
        self.assertIn("|ToDo: TD-1>", _texts(blocks, "mrkdwn")[0])

    def test_hostile_subject_stays_literal(self):
        hostile = "<!channel> *urgent* <https://evil.example|click>"
        blocks = parent_blocks(_thread(subject_of_first_mail=hostile))
        self.assertEqual(blocks[0]["text"], {"type": "plain_text", "text": hostile, "emoji": False})
        self.assertNotIn("<!channel>", parent_text(_thread(subject_of_first_mail=hostile)))


def _header(blocks):
    """The elements of a reply's first block: the sender line, as literal rich text."""
    block = blocks[0]
    assert block["type"] == "rich_text", block
    return block["elements"][0]["elements"]


def _header_text(blocks):
    return "".join(element["text"] for element in _header(blocks))


def _body_elements(blocks):
    block = blocks[1]
    assert block["type"] == "rich_text", block
    (section,) = block["elements"]
    return section["elements"]


def _body(blocks):
    """The text of a reply's second block: the email body, as one literal rich-text element."""
    (element,) = _body_elements(blocks)
    assert element.keys() == {"type", "text"} and element["type"] == "text", element
    return element["text"]


def _cut_body(blocks):
    """A body that was cut: its literal text, and the link to the rest that follows it."""
    text, link = _body_elements(blocks)
    assert text.keys() == {"type", "text"} and text["type"] == "text", text
    return text["text"], link


class TestReplyBlocks(IntegrationTestCase):
    def test_body_keeps_its_line_breaks(self):
        """Slack shows a plain_text section as one run-on paragraph; rich text keeps the email's lines."""
        body = "Hi Bob,\n\nTwo points:\n- first\n- second\n\nAnn"
        self.assertEqual(_body(reply_blocks(_email(plain_content=f"\n{body}\n"), now=NOW)), body)

    def test_email_older_than_an_hour_shows_its_date(self):
        blocks = reply_blocks(_email(date_and_time="2026-01-03 17:58:00"), now=NOW)
        self.assertEqual(
            _header(blocks),
            [
                {"type": "text", "text": "Ann Lee", "style": {"bold": True}},
                {"type": "text", "text": "  ·  3 Jan 2026, 17:58"},
            ],
        )

    def test_no_link_on_a_reply_that_is_not_cut(self):
        self.assertNotIn("http", json.dumps(reply_blocks(_email(), now=NOW)))

    def test_sender_falls_back_to_the_address_unchanged(self):
        blocks = reply_blocks(_email(sender="no_reply@example.com", sender_full_name=None), now=NOW)
        self.assertEqual(_header_text(blocks), "no_reply@example.com")

    def test_hostile_text_cannot_mention_or_format(self):
        """Nothing from an email reaches an object Slack parses: no mrkdwn anywhere in a reply."""
        hostile = "<!channel> <@U123> *bold* :tada: <https://evil.example|click>"
        blocks = reply_blocks(_email(sender_full_name=hostile, plain_content=hostile), now=NOW)
        self.assertEqual(_header(blocks), [{"type": "text", "text": hostile, "style": {"bold": True}}])
        self.assertEqual(_body(blocks), hostile)
        self.assertNotIn("mrkdwn", json.dumps(blocks))
        self.assertNotIn("<!channel>", reply_text(_email(sender_full_name=hostile, plain_content=hostile)))

    def test_empty_body(self):
        """An HTML-only email has no plain text; Slack rejects an empty text object."""
        for empty in (None, "", "   \n"):
            with self.subTest(body=empty):
                self.assertEqual(_body(reply_blocks(_email(plain_content=empty), now=NOW)), "(no text)")

    def test_missing_sender_and_date(self):
        blocks = reply_blocks(_email(sender=None, sender_full_name=None, date_and_time=None), now=NOW)
        self.assertEqual(_header_text(blocks), "Unknown sender")

    def test_long_body_is_cut_with_a_link_to_the_rest(self):
        text, link = _cut_body(reply_blocks(_email(plain_content="x" * 5000), now=NOW))
        # A single word longer than the limit can only be cut inside it
        self.assertEqual(text, "x" * BODY_LIMIT + "\n… ")
        self.assertEqual(
            link,
            {"type": "link", "url": frappe.utils.get_url_to_form("Gmail Thread", "t1"), "text": "continued in the ERP"},
        )

    def test_long_body_is_cut_after_a_whole_word(self):
        words = "abcdefg " * 600
        # The limit falls inside a word, so a plain cut would split it
        self.assertNotEqual(words[BODY_LIMIT - 1], " ")
        self.assertNotEqual(words[BODY_LIMIT], " ")
        text, _link = _cut_body(reply_blocks(_email(plain_content=words), now=NOW))
        kept = text.removesuffix("\n… ")
        self.assertTrue(words.startswith(kept))
        self.assertTrue(kept.endswith(" abcdefg"))
        self.assertGreater(len(kept), BODY_LIMIT - len("abcdefg "))

    def test_any_kind_of_space_ends_a_word(self):
        """Text made from HTML has non-breaking spaces; stored plain text has CRLF line ends."""
        for space in ("\n", "\r\n", "\t", "\xa0", "\u2009"):
            with self.subTest(space=repr(space)):
                words = f"abcdefg{space}" * 600
                text, _link = _cut_body(reply_blocks(_email(plain_content=words), now=NOW))
                kept = text.removesuffix("\n… ")
                self.assertTrue(words.startswith(kept))
                self.assertTrue(kept.endswith("abcdefg"))
                self.assertGreater(len(kept), BODY_LIMIT - 10)

    def test_a_space_right_at_the_limit_keeps_everything_before_it(self):
        """The limit falls between two words: nothing is given up, though an earlier space is in reach."""
        kept = "a" * (BODY_LIMIT - 50) + " " + "b" * 49
        text, _link = _cut_body(reply_blocks(_email(plain_content=kept + " more words"), now=NOW))
        self.assertEqual(text, kept + "\n… ")

    def test_a_cut_goes_back_at_most_the_backoff_to_end_on_a_word(self):
        """A word that would cost more than WORD_BACKOFF characters is cut inside instead."""
        edge = BODY_LIMIT - WORD_BACKOFF
        reachable = "x" * edge + " " + "y" * 2000
        text, _link = _cut_body(reply_blocks(_email(plain_content=reachable), now=NOW))
        self.assertEqual(text, "x" * edge + "\n… ")
        too_far = "hi " + "x" * 5000
        text, _link = _cut_body(reply_blocks(_email(plain_content=too_far), now=NOW))
        self.assertEqual(text, too_far[:BODY_LIMIT] + "\n… ")

    def test_notification_text_of_a_cut_body_has_no_note(self):
        self.assertEqual(reply_text(_email(plain_content="w" * 5000)), "Ann Lee: " + "w" * 150)

    def test_body_at_the_limit_is_not_cut(self):
        body = "y" * BODY_LIMIT
        self.assertEqual(_body(reply_blocks(_email(plain_content=body), now=NOW)), body)

    def test_attachment_names(self):
        data = json.dumps(
            [{"file_name": "plan.pdf", "file_doc_name": "F1"}, {"file_name": "<!here>.png", "file_doc_name": "F2"}]
        )
        blocks = reply_blocks(_email(attachments_data=data), now=NOW)
        # The whole block as Slack gets it: a block of another shape is refused, and the email with it
        self.assertEqual(
            blocks[-1],
            {
                "type": "context",
                "elements": [{"type": "plain_text", "text": "Attachments: plan.pdf, <!here>.png", "emoji": False}],
            },
        )

    def test_unreadable_attachment_data_counts_as_none(self):
        for data in ("not json", json.dumps({"file_name": "x"}), []):
            with self.subTest(data=data):
                texts = _texts(reply_blocks(_email(attachments_data=data), now=NOW), "plain_text")
                self.assertFalse([t for t in texts if t.startswith("Attachments")])


class TestOrderAndNotes(IntegrationTestCase):
    def test_sorted_emails_puts_undated_last(self):
        emails = [
            _email(name="b", idx=1, date_and_time=None),
            _email(name="a", idx=2, date_and_time="2026-01-01 09:00:00"),
        ]
        self.assertEqual([e.name for e in sorted_emails(_thread(emails=emails))], ["a", "b"])

    def test_stop_and_resume_notes_name_the_user_literally(self):
        self.assertEqual(
            _texts(stopped_blocks("<!here> Ann"), "plain_text"),
            ["Mirroring of this email thread was stopped by <!here> Ann. New emails will not appear here."],
        )
        self.assertEqual(
            _texts(resumed_blocks("Ann"), "plain_text"), ["Mirroring of this email thread was resumed by Ann."]
        )
