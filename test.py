import datetime
import gzip
import imaplib
import io
import json
import os
import re
import runpy
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import requests
from html2text import html2text

import daemon
import mail_parser
from config import get_config
from connection import IMAPClient
from extract_raw_content import constants, html, text, utils
from mail_parser import get_text, get_to_plus, parse_mail_from_bytes, serialize_mail

# ---------------------------------------------------------------------
# Compatibility layer for the new (clean_html, quote_html) API introduced in
# fix_quotes_and_encoding.  The existing tests expect the *clean* body
# only, so we wrap the function to return element 0 of the tuple.
# ---------------------------------------------------------------------
_orig_extract = html.strip_email_quote  # save the real one


def _extract_clean(body):
    """Return only the cleaned HTML body; discard quotation."""
    clean_html, _quote_html = _orig_extract(body)
    return clean_html  # old tests need just this


# Monkey-patch ONLY the symbol that the tests call directly.
# mail_parser already imported the original before this patch,
# so its get_text() continues to receive the full (clean, quote) tuple.
html.extract_from_html = _extract_clean

# ---------------------------------------------------------------------


STANDARD_REPLIES = "mails/standard_replies"
RE_WHITESPACE = re.compile(r"\s")
RE_DOUBLE_WHITESPACE = re.compile(r"\s")


def get_email_as_bytes(name):
    with open(
        os.path.join(
            os.path.dirname(__file__),
            "mails",
            name,
        ),
        "rb",
    ) as f:
        return f.read()


class TestMain(unittest.TestCase):
    def test_disposition_notification(self):
        mail = get_email_as_bytes("disposition-notification.eml")
        body = serialize_mail(mail)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))
        self.assertEqual(
            "disposition-notification", manifest["headers"]["auto_reply_type"]
        )

    def test_vacation_reply(self):
        mail = get_email_as_bytes("vacation-reply.eml")
        body = serialize_mail(mail)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))
        self.assertEqual("vacation-reply", manifest["headers"]["auto_reply_type"])

    def test_html_only(self):
        mail = get_email_as_bytes("html_only.eml")
        body = serialize_mail(mail)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))
        self.assertTrue(manifest["text"]["content"])
        self.assertTrue(manifest["text"]["html_content"])

    def test_auto_reply_type_none(self):
        """A normal email must not be flagged as an auto-reply."""
        mail = get_email_as_bytes("html_only.eml")
        body = serialize_mail(mail)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))
        self.assertIsNone(manifest["headers"]["auto_reply_type"])

    def test_manifest_headers(self):
        """Subject, to, from, date, message_id are all parsed from the EML."""
        mail = get_email_as_bytes("vacation-reply.eml")
        body = serialize_mail(mail)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))
        headers = manifest["headers"]
        self.assertIn("user-b@siecobywatelska.pl", headers["to"])
        self.assertIn("user-a@siecobywatelska.pl", headers["from"])
        self.assertEqual("<E1fk6QU-00CPTw-Ey@s50.hekko.net.pl>", headers["message_id"])
        self.assertTrue(headers["date"].startswith("2018-07-30"))

    def test_attachment_extraction(self):
        """
        An EML with one attachment produces files_count=1 and a readable
        attachment part.
        """
        raw = get_email_as_bytes(
            "Re Wniosek o informację dot. publikacji rejestru umów.eml"
        )
        parts = serialize_mail(raw)
        manifest = json.loads(
            next(v for k, v in parts if k == "manifest")[1].read().decode("utf-8")
        )
        self.assertEqual(1, manifest["files_count"])

        attachments = [(k, v) for k, v in parts if k == "attachment"]
        self.assertEqual(1, len(attachments))
        filename, content_io, _mime = attachments[0][1]
        self.assertEqual("OR.1434.76.2025 fedrowanie.pdf", filename)
        self.assertGreater(len(content_io.read()), 0)

    def test_attachment_rfc2047_encoded_name(self):
        """
        Attachment whose filename is RFC2047-encoded in Content-Type: name= (no
        Content-Disposition filename= parameter) must be decoded to plain Unicode.
        """
        raw = get_email_as_bytes("us_augustow.eml")
        parts = serialize_mail(raw)
        manifest = json.loads(
            next(v for k, v in parts if k == "manifest")[1].read().decode("utf-8")
        )
        self.assertEqual(1, manifest["files_count"])

        attachments = [(k, v) for k, v in parts if k == "attachment"]
        self.assertEqual(1, len(attachments))
        filename, content_io, _mime = attachments[0][1]
        self.assertEqual(
            "Odpowiedź na wniosek o udostępnienie informacji publicznej"
            " - Sieć Obywatelska Watchdog Polska.docx.pdf",
            filename,
        )
        self.assertGreater(len(content_io.read()), 0)

    def test_eml_compression(self):
        """
        compress_eml=True produces a gzip-compressed eml that round-trips
        to the original.
        """
        raw = get_email_as_bytes("vacation-reply.eml")
        parts = serialize_mail(raw, compress_eml=True)
        body_map = {k: v for k, v in parts}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))

        self.assertTrue(manifest["eml"]["compressed"])
        eml_filename, eml_io, _mime = body_map["eml"]
        self.assertTrue(eml_filename.endswith(".eml.gz"))
        self.assertEqual(raw, gzip.decompress(eml_io.read()))

    def test_get_delimiter(self):
        self.assertEqual("\r\n", text.get_delimiter("abc\r\n123"))
        self.assertEqual("\n", text.get_delimiter("abc\n123"))
        self.assertEqual("\n", text.get_delimiter("abc"))

    def test_html_to_text(self):
        html = """<body>
<p>Hello world!</p>
<br>
<ul>
<li>One!</li>
<li>Two</li>
</ul>
<p>
Haha
</p>
</body>"""
        text = html2text(html)
        self.assertEqual("Hello world!\n\n  \n\n  * One!\n  * Two\n\nHaha\n\n", text)
        self.assertEqual("**привет!**\n\n", html2text("<b>привет!</b>"))

        html = "<body><br/><br/>Hi</body>"
        self.assertEqual("  \n  \nHi\n\n", html2text(html))

        html = """Hi
<style type="text/css">

div, p, li {

font: 13px 'Lucida Grande', Arial, sans-serif;

}
</style>

<style type="text/css">

h1 {

font: 13px 'Lucida Grande', Arial, sans-serif;

}
</style>"""
        self.assertEqual("Hi\n\n", html2text(html))

        html = """<div>
<!-- COMMENT 1 -->
<span>TEXT 1</span>
<p>TEXT 2 <!-- COMMENT 2 --></p>
</div>"""
        self.assertEqual("TEXT 1\n\nTEXT 2\n\n", html2text(html))

    def test_comment_no_parent(self):
        s = "<!-- COMMENT 1 --> no comment"
        d = html2text(s)
        self.assertEqual("no comment\n\n", d)

    # @patch.object(utils, "html_fromstring", Mock(return_value=None))
    def test_bad_html_to_text(self):
        bad_html = "one<br>two<br>three"
        self.assertEqual("one  \ntwo  \nthree\n\n", html2text(bad_html))

    def test_quotation_splitter_inside_blockquote(self):
        msg_body = """Reply
<blockquote>

<div>
    On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:
</div>

<div>
    Test
</div>

</blockquote>"""

        self.assertEqual(
            "Reply",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_quotation_splitter_outside_blockquote(self):
        msg_body = """Reply

<div>
On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:
</div>

<blockquote>
<div>
    Test
</div>
</blockquote>
"""
        self.assertEqual(
            "Reply<div>On11-Apr-2011,at6:54PM,Bob&lt;bob@example.com&gt;"
            + "wrote:</div>",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_regular_blockquote(self):
        msg_body = """Reply
<blockquote>Regular</blockquote>

<div>
On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:
</div>

<blockquote>
<div>
    <blockquote>Nested</blockquote>
</div>
</blockquote>
"""
        self.assertEqual(
            "Reply<div>On11-Apr-2011,at6:54PM,Bob&lt;bob@example.com&gt;wrote:</div>",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_no_blockquote(self):
        msg_body = """
<html>
<body>
Reply

<div>
On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:
</div>

<div>
Test
</div>
</body>
</html>
"""
        self.assertEqual(
            RE_WHITESPACE.sub("", msg_body),
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_empty_body(self):
        self.assertEqual("", html.extract_from_html(""))

    def test_validate_output_html(self):
        msg_body = """Reply
<div>
On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:

    <blockquote>
    <div>
        Test
    </div>
    </blockquote>
</div>

<div/>
"""
        out = html.extract_from_html(msg_body)
        # TODO: Validate HTML output
        # self.assertTrue(
        #     "<html>" in out and "</html>" in out,
        #     "Invalid HTML - <html>/</html> tag not present",
        # )
        self.assertTrue(
            "<div/>" not in out, "Invalid HTML output - <div/> element is not valid"
        )

    def test_gmail_quote(self):
        msg_body = """Reply
<div class="gmail_quote">
<div class="gmail_quote">
    On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:
    <div>
    Test
    </div>
</div>
</div>"""
        self.assertEqual(
            "Reply",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_gmail_quote_compact(self):
        msg_body = (
            "Reply"
            '<div class="gmail_quote">'
            '<div class="gmail_quote">'
            + "On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:"
            "<div>Test</div>"
            "</div>"
            "</div>"
        )
        self.assertEqual(
            "Reply",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_gmail_quote_blockquote(self):
        msg_body = """Message
<blockquote class="gmail_quote">
<div class="gmail_default">
    My name is William Shakespeare.
    <br/>
</div>
</blockquote>"""
        self.assertEqual(
            RE_WHITESPACE.sub("", "Message"),
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_blockquote_disclaimer(self):
        msg_body = """
<html>
<body>
<div>
    <div>
    message
    </div>
    <blockquote>
    Quote
    </blockquote>
</div>
<div>
    disclaimer
</div>
</body>
</html>
"""

        stripped_html = """
<html>
<body>
<div>
<div>
    message
    </div>

    </div>
<div>
    disclaimer
</div>
</body>
</html>
"""
        self.assertEqual(
            RE_WHITESPACE.sub("", stripped_html),
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_date_block(self):
        msg_body = """
<div>
message<br>
<div>
    <hr>
    Date: Fri, 23 Mar 2012 12:35:31 -0600<br>
    To: <a href="mailto:bob@example.com">bob@example.com</a><br>
    From: <a href="mailto:rob@example.com">rob@example.com</a><br>
    Subject: You Have New Mail From Mary!<br><br>

    text
</div>
</div>
"""
        self.assertEqual(
            "<div>message<br/><div></div></div>",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_from_block(self):
        msg_body = """<div>
message<br>
<div>
<hr>
From: <a href="mailto:bob@example.com">bob@example.com</a><br>
Date: Fri, 23 Mar 2012 12:35:31 -0600<br>
To: <a href="mailto:rob@example.com">rob@example.com</a><br>
Subject: You Have New Mail From Mary!<br><br>

text
</div></div>
"""
        self.assertEqual(
            "<div>message<br/><div></div></div>",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def test_reply_shares_div_with_from_block(self):
        msg_body = """
<body>
<div>

    Blah<br><br>

    <hr>Date: Tue, 22 May 2012 18:29:16 -0600<br>
    To: xx@hotmail.ca<br>
    From: quickemail@ashleymadison.com<br>
    Subject: You Have New Mail From x!<br><br>

</div>
</body>"""
        reply = html.extract_from_html(msg_body)
        self.assertEqual(
            "<body><div>Blah<br/><br/></div></body>",
            RE_WHITESPACE.sub("", reply),
        )

    def test_reply_quotations_share_block(self):
        stripped_html = text.extract_non_quoted_from_plain(
            get_email_as_bytes("reply-quotations-share-block.eml").decode("utf-8")
        )
        self.assertTrue(stripped_html)
        self.assertTrue("From" not in stripped_html)

    def test_OLK_SRC_BODY_SECTION_stripped(self):
        self.assertEqual(
            "<html><body><div>Reply</div></body></html>",
            RE_WHITESPACE.sub(
                "",
                html.extract_from_html(get_email_as_bytes("OLK_SRC_BODY_SECTION.html")),
            ),
        )

    def test_reply_separated_by_hr(self):
        self.assertEqual(
            "<html><body><div>Hi<div>there</div><div>Bob</div></div></body></html>",
            RE_WHITESPACE.sub(
                "",
                html.extract_from_html(
                    get_email_as_bytes("reply-separated-by-hr.html")
                ),
            ),
        )

    def test_from_block_and_quotations_in_separate_divs(self):
        msg_body = """
Reply
<div>
<hr/>
<div>
    <font>
    <b>From: bob@example.com</b>
    <b>Date: Thu, 24 Mar 2016 08:07:12 -0700</b>
    </font>
</div>
<div>
    Quoted message
</div>
</div>
"""
        self.assertEqual(
            "Reply<div></div>",
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    def extract_reply_and_check(self, filename):
        kwargs = {}
        kwargs["encoding"] = "utf-8"

        with open(filename, **kwargs) as f:
            msg_body = f.read()
            reply = html.extract_from_html(msg_body)
            plain_reply = html2text(reply)

            self.assertIn(
                RE_WHITESPACE.sub("", "Hi. I am fine.\n\nThanks,\nAlex"),
                RE_WHITESPACE.sub("", plain_reply),
            )
            self.assertNotIn(
                RE_WHITESPACE.sub("", "Hello! How are you?"),
                RE_WHITESPACE.sub("", plain_reply),
            )

    def test_CRLF(self):
        """CR is not converted to '&#13;'"""
        symbol = "&#13;"
        extracted = html.extract_from_html("<html>\r\n</html>")
        self.assertFalse(symbol in extracted)
        self.assertEqual("<html></html>", RE_WHITESPACE.sub("", extracted))

        msg_body = """My
reply
<blockquote>

<div>
    On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:
</div>

<div>
    Test
</div>

</blockquote>"""
        msg_body = msg_body.replace("\n", "\r\n")
        extracted = html.extract_from_html(msg_body)
        self.assertFalse(symbol in extracted)
        # Keep new lines otherwise "My reply" becomes one word - "Myreply"
        self.assertEqual("My\r\nreply\r\n", extracted)

    def test_gmail_forwarded_msg(self):
        msg_body = (
            '<div dir="ltr"><br>'
            + '<div class="gmail_quote">---------- Forwarded message ----------<br>'
            + 'From: <b class="gmail_sendername">Bob</b> <span dir="ltr">'
            + '&lt;<a href="mailto:bob@example.com">bob@example.com</a>&gt;'
            + "</span><br>Date: Fri, Feb 11, 2010 at 5:59 PM<br>"
            + "Subject: Bob WFH today<br>To: Mary &lt;"
            + '<a href="mailto:mary@example.com">'
            + 'mary@example.com</a>&gt;<br><br><br><div dir="ltr">eom</div>'
            + "</div><br></div>"
        )
        extracted = html.extract_from_html(msg_body)
        self.assertEqual(
            RE_WHITESPACE.sub("", '<divdir="ltr"><br/><br/></div>'),
            RE_WHITESPACE.sub("", extracted),
        )

    def test_readable_html_empty(self):
        msg_body = """
<blockquote>
Reply
<div>
    On 11-Apr-2011, at 6:54 PM, Bob &lt;bob@example.com&gt; wrote:
</div>

<div>
    Test
</div>

</blockquote>"""

        self.assertEqual(
            RE_WHITESPACE.sub("", ""),
            RE_WHITESPACE.sub("", html.extract_from_html(msg_body)),
        )

    # @patch.object(html, "html_document_fromstring", Mock(return_value=None))
    def test_bad_html(self):
        bad_html = "<html></html>"
        self.assertEqual(bad_html, html.extract_from_html(bad_html))

    def test_gmail_reply(self):
        self.extract_reply_and_check("mails/html_replies/gmail.html")

    def test_mail_ru_reply(self):
        self.extract_reply_and_check("mails/html_replies/mail_ru.html")

    def test_hotmail_reply(self):
        self.extract_reply_and_check("mails/html_replies/hotmail.html")

    def test_ms_outlook_2003_reply(self):
        self.extract_reply_and_check("mails/html_replies/ms_outlook_2003.html")

    def test_ms_outlook_2007_reply(self):
        self.extract_reply_and_check("mails/html_replies/ms_outlook_2007.html")

    def test_ms_outlook_2010_reply(self):
        self.extract_reply_and_check("mails/html_replies/ms_outlook_2010.html")

    def test_thunderbird_reply(self):
        self.extract_reply_and_check("mails/html_replies/thunderbird.html")

    def test_windows_mail_reply(self):
        self.extract_reply_and_check("mails/html_replies/windows_mail.html")

    def test_yandex_ru_reply(self):
        self.extract_reply_and_check("mails/html_replies/yandex_ru.html")

    @patch.object(constants, "MAX_LINES_COUNT", 1)
    def test_too_many_lines(self):
        msg_body = """Test reply
Hi
-----Original Message-----

Test"""
        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_pattern_on_date_somebody_wrote(self):
        msg_body = """Test reply

On 11-Apr-2011, at 6:54 PM, Roman Tkachenko <romant@example.com> wrote:

>
> Test
>
> Roman"""

        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_pattern_on_date_polymail(self):
        msg_body = """Test reply

On Tue, Apr 11, 2017 at 10:07 PM John Smith

<
mailto:John Smith <johnsmith@gmail.com>
> wrote:
Test quoted data
"""

        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_pattern_sent_from_samsung_smb_wrote(self):
        msg_body = """Test reply

Sent from Samsung MobileName <address@example.com> wrote:

>
> Test
>
> Roman"""

        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_pattern_on_date_wrote_somebody(self):
        self.assertEqual(
            "Lorem",
            text.extract_non_quoted_from_plain("""Lorem

Op 13-02-2014 3:18 schreef Julius Caesar <pantheon@rome.com>:

Veniam laborum mlkshk kale chips authentic.
Normcore mumblecore laboris, fanny pack readymade eu blog chia pop-up
freegan enim master cleanse.
"""),
        )

    def test_pattern_on_date_somebody_wrote_date_with_slashes(self):
        msg_body = """Test reply

On 04/19/2011 07:10 AM, Roman Tkachenko wrote:

>
> Test.
>
> Roman"""
        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_date_time_email_splitter(self):
        msg_body = """Test reply

2014-10-17 11:28 GMT+03:00 Postmaster <
postmaster@sandboxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx.mailgun.org>:

> First from site
>
    """
        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_pattern_on_date_somebody_wrote_allows_space_in_front(self):
        msg_body = """Thanks Thanmai
On Mar 8, 2012 9:59 AM, "Example.com" <
r+7f1b094ceb90e18cca93d53d3703feae@example.com> wrote:


>**
>  Blah-blah-blah"""
        self.assertEqual("Thanks Thanmai", text.extract_non_quoted_from_plain(msg_body))

    def test_pattern_on_date_somebody_sent(self):
        msg_body = """Test reply

On 11-Apr-2011, at 6:54 PM, Roman Tkachenko <romant@example.com> sent:

>
> Test
>
> Roman"""
        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_appointment(self):
        msg_body = """Response

    10/19/2017 @ 9:30 am for physical therapy
    Bla
    1517 4th Avenue Ste 300
    London CA 19129, 555-421-6780

    John Doe, FCLS
    Mailgun Inc
    555-941-0697

    From: from@example.com [mailto:from@example.com]
    Sent: Wednesday, October 18, 2017 2:05 PM
    To: John Doer - SIU <jd@example.com>
    Subject: RE: Claim # 5551188-1

    Text"""

        expected = """Response

    10/19/2017 @ 9:30 am for physical therapy
    Bla
    1517 4th Avenue Ste 300
    London CA 19129, 555-421-6780

    John Doe, FCLS
    Mailgun Inc
    555-941-0697"""
        self.assertEqual(expected, text.extract_non_quoted_from_plain(msg_body))

    def test_line_starts_with_on(self):
        msg_body = """Blah-blah-blah
On blah-blah-blah"""
        self.assertEqual(msg_body, text.extract_non_quoted_from_plain(msg_body))

    def test_reply_and_quotation_splitter_share_line(self):
        # reply lines and 'On <date> <person> wrote:' splitter pattern
        # are on the same line
        msg_body = """reply On Wed, Apr 4, 2012 at 3:59 PM, bob@example.com wrote:
> Hi"""
        self.assertEqual("reply", text.extract_non_quoted_from_plain(msg_body))

        # test pattern '--- On <date> <person> wrote:' with reply text on
        # the same line
        msg_body = """reply--- On Wed, Apr 4, 2012 at 3:59 PM, me@domain.com wrote:
> Hi"""
        self.assertEqual("reply", text.extract_non_quoted_from_plain(msg_body))

        # test pattern '--- On <date> <person> wrote:' with reply text containing
        # '-' symbol
        msg_body = """reply
bla-bla - bla--- On Wed, Apr 4, 2012 at 3:59 PM, me@domain.com wrote:
> Hi"""
        reply = """reply
bla-bla - bla"""

        self.assertEqual(reply, text.extract_non_quoted_from_plain(msg_body))

    def test_android_wrote(self):
        msg_body = """Test reply

---- John Smith wrote ----

> quoted
> text
"""
        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_reply_wraps_quotations(self):
        msg_body = """Test reply

On 04/19/2011 07:10 AM, Roman Tkachenko wrote:

>
> Test

Regards, Roman"""

        reply = """Test reply

Regards, Roman"""

        self.assertEqual(reply, text.extract_non_quoted_from_plain(msg_body))

    def test_reply_wraps_nested_quotations(self):
        msg_body = """Test reply
On 04/19/2011 07:10 AM, Roman Tkachenko wrote:

>Test test
>On 04/19/2011 07:10 AM, Roman Tkachenko wrote:
>
>>
>> Test.
>>
>> Roman

Regards, Roman"""

        reply = """Test reply
Regards, Roman"""
        self.assertEqual(reply, text.extract_non_quoted_from_plain(msg_body))

    def test_quotation_separator_takes_2_lines(self):
        msg_body = """Test reply

On Fri, May 6, 2011 at 6:03 PM, Roman Tkachenko from Hacker News
<roman@definebox.com> wrote:

> Test.
>
> Roman

Regards, Roman"""

        reply = """Test reply

Regards, Roman"""
        self.assertEqual(reply, text.extract_non_quoted_from_plain(msg_body))

    def test_quotation_separator_takes_3_lines(self):
        msg_body = """Test reply

On Nov 30, 2011, at 12:47 PM, Somebody <
416ffd3258d4d2fa4c85cfa4c44e1721d66e3e8f4@somebody.domain.com>
wrote:

Test message
"""
        self.assertEqual("Test reply", text.extract_non_quoted_from_plain(msg_body))

    def test_short_quotation(self):
        msg_body = """Hi

On 04/19/2011 07:10 AM, Roman Tkachenko wrote:

> Hello"""
        self.assertEqual("Hi", text.extract_non_quoted_from_plain(msg_body))

    def test_with_indent(self):
        msg_body = """
YOLO salvia cillum kogi typewriter mumblecore cardigan skateboard Austin.

------On 12/29/1987 17:32 PM, Julius Caesar wrote-----

Brunch mumblecore pug Marfa tofu, irure taxidermy hoodie readymade pariatur.
    """
        self.assertEqual(
            "YOLO salvia cillum kogi typewriter mumblecore cardigan skateboard Austin.",
            text.extract_non_quoted_from_plain(msg_body),
        )

    def test_short_quotation_with_newline(self):
        msg_body = """Btw blah blah...

On Tue, Jan 27, 2015 at 12:42 PM -0800, "Company" <christine.XXX@XXX.com> wrote:

Hi Mark,
Blah blah? 
Thanks,Christine 

On Jan 27, 2015, at 11:55 AM, Mark XXX <mark@XXX.com> wrote:

Lorem ipsum?
Mark

Sent from Acompli"""
        self.assertEqual(
            "Btw blah blah...", text.extract_non_quoted_from_plain(msg_body)
        )

    def test_pattern_date_email_with_unicode(self):
        msg_body = """Replying ok
2011/4/7 Nathan \xd0\xb8ova <support@example.com>

>  Cool beans, scro"""
        self.assertEqual("Replying ok", text.extract_non_quoted_from_plain(msg_body))

    def test_english_from_block(self):
        self.assertEqual(
            "Allo! Follow up MIME!",
            text.extract_non_quoted_from_plain("""Allo! Follow up MIME!

From: somebody@example.com
Sent: March-19-11 5:42 PM
To: Somebody
Subject: The manager has commented on your Loop

Blah-blah-blah
"""),
        )

    def test_german_from_block(self):
        self.assertEqual(
            "Allo! Follow up MIME!",
            text.extract_non_quoted_from_plain("""Allo! Follow up MIME!

Von: somebody@example.com
Gesendet: Dienstag, 25. November 2014 14:59
An: Somebody
Betreff: The manager has commented on your Loop

Blah-blah-blah
"""),
        )

    def test_french_multiline_from_block(self):
        self.assertEqual(
            "Lorem ipsum",
            text.extract_non_quoted_from_plain("""Lorem ipsum

De : Brendan xxx [mailto:brendan.xxx@xxx.com]
Envoyé : vendredi 23 janvier 2015 16:39
À : Camille XXX
Objet : Follow Up

Blah-blah-blah
"""),
        )

    def test_french_from_block(self):
        self.assertEqual(
            "Lorem ipsum",
            text.extract_non_quoted_from_plain("""Lorem ipsum

    Le 23 janv. 2015 à 22:03, Brendan xxx
    <brendan.xxx@xxx.com<mailto:brendan.xxx@xxx.com>> a écrit:

    Bonjour!"""),
        )

    def test_polish_from_block(self):
        self.assertEqual(
            "Lorem ipsum",
            text.extract_non_quoted_from_plain("""Lorem ipsum

W dniu 28 stycznia 2015 01:53 użytkownik Zoe xxx <zoe.xxx@xxx.com>
napisał:

Blah!
"""),
        )

    def test_danish_from_block(self):
        self.assertEqual(
            "Allo! Follow up MIME!",
            text.extract_non_quoted_from_plain("""Allo! Follow up MIME!

Fra: somebody@example.com
Sendt: 19. march 2011 12:10
Til: Somebody
Emne: The manager has commented on your Loop

Blah-blah-blah
"""),
        )

    def test_swedish_from_block(self):
        self.assertEqual(
            "Allo! Follow up MIME!",
            text.extract_non_quoted_from_plain("""Allo! Follow up MIME!
Från: Anno Sportel [mailto:anno.spoel@hsbcssad.com]
Skickat: den 26 augusti 2015 14:45
Till: Isacson Leiff
Ämne: RE: Week 36

Blah-blah-blah
"""),
        )

    def test_swedish_from_line(self):
        self.assertEqual(
            "Lorem",
            text.extract_non_quoted_from_plain("""Lorem
Den 14 september, 2015 02:23:18, Valentino Rudy (valentino@rudy.be) skrev:

Veniam laborum mlkshk kale chips authentic.
Normcore mumblecore laboris, fanny pack
readymade eu blog chia pop-up freegan enim master cleanse.
"""),
        )

    def test_norwegian_from_line(self):
        self.assertEqual(
            "Lorem",
            text.extract_non_quoted_from_plain("""Lorem
På 14 september 2015 på 02:23:18, Valentino Rudy (valentino@rudy.be) skrev:

Veniam laborum mlkshk kale chips authentic.
Normcore mumblecore laboris, fanny pack
readymade eu blog chia pop-up freegan enim master cleanse.
"""),
        )

    def test_dutch_from_block(self):
        self.assertEqual(
            "Gluten-free culpa lo-fi et nesciunt nostrud.",
            text.extract_non_quoted_from_plain(
                """Gluten-free culpa lo-fi et nesciunt nostrud.

Op 17-feb.-2015, om 13:18 heeft Julius Caesar
<pantheon@rome.com> het volgende geschreven:

Small batch beard laboris tempor, non listicle hella Tumblr heirloom.
"""
            ),
        )

    def test_vietnamese_from_block(self):
        self.assertEqual(
            "Hello",
            text.extract_non_quoted_from_plain("""Hello

Vào 14:24 8 tháng 6, 2017, Hùng Nguyễn <hungnguyen@xxx.com> đã viết:

> Xin chào
"""),
        )

    def test_quotation_marker_false_positive(self):
        msg_body = """Visit us now for assistance...
>>> >>>  http://www.domain.com <<<
Visit our site by clicking the link above"""
        self.assertEqual(msg_body, text.extract_non_quoted_from_plain(msg_body))

    def test_link_closed_with_quotation_marker_on_new_line(self):
        msg_body = """8.45am-1pm

From: somebody@example.com
Date: Wed, 16 May 2012 00:15:02 -0600

<http://email.example.com/c/dHJhY2tpbmdfY29kZT1mMDdjYzBmNzM1ZjYzMGIxNT
>  <bob@example.com <mailto:bob@example.com> >

Requester: """
        self.assertEqual("8.45am-1pm", text.extract_non_quoted_from_plain(msg_body))

    def test_link_breaks_quotation_markers_sequence(self):
        # link starts and ends on the same line
        msg_body = """Blah

On Thursday, October 25, 2012 at 3:03 PM, life is short. on Bob wrote:

>
> Post a response by replying to this email
>
(http://example.com/c/YzOTYzMmE) >
> life is short. (http://example.com/c/YzMmE)
>
"""
        self.assertEqual("Blah", text.extract_non_quoted_from_plain(msg_body))

        # link starts after some text on one line and ends on another
        msg_body = """Blah

On Monday, 24 September, 2012 at 3:46 PM, bob wrote:

> [Ticket #50] test from bob
>
> View ticket (http://example.com/action
_nonce=3dd518)
>
"""
        self.assertEqual("Blah", text.extract_non_quoted_from_plain(msg_body))

    def test_from_block_starts_with_date(self):
        msg_body = """Blah

Date: Wed, 16 May 2012 00:15:02 -0600
To: klizhentas@example.com

"""
        self.assertEqual("Blah", text.extract_non_quoted_from_plain(msg_body))

    def test_bold_from_block(self):
        msg_body = """Hi

*From:* bob@example.com [mailto:
bob@example.com]
*Sent:* Wednesday, June 27, 2012 3:05 PM
*To:* travis@example.com
*Subject:* Hello

"""
        self.assertEqual("Hi", text.extract_non_quoted_from_plain(msg_body))

    def test_weird_date_format_in_date_block(self):
        msg_body = """Blah
Date: Fri=2C 28 Sep 2012 10:55:48 +0000
From: tickets@example.com
To: bob@example.com
Subject: [Ticket #8] Test

"""
        self.assertEqual("Blah", text.extract_non_quoted_from_plain(msg_body))

    def test_dont_parse_quotations_for_forwarded_messages(self):
        msg_body = """FYI

---------- Forwarded message ----------
From: bob@example.com
Date: Tue, Sep 4, 2012 at 1:35 PM
Subject: Two
line subject
To: rob@example.com

Text"""
        self.assertEqual(msg_body, text.extract_non_quoted_from_plain(msg_body))

    def test_forwarded_message_in_quotations(self):
        msg_body = """Blah

-----Original Message-----

FYI

---------- Forwarded message ----------
From: bob@example.com
Date: Tue, Sep 4, 2012 at 1:35 PM
Subject: Two
line subject
To: rob@example.com

"""
        self.assertEqual("Blah", text.extract_non_quoted_from_plain(msg_body))

    def test_mark_message_lines(self):
        # e - empty line
        # s - splitter line
        # m - line starting with quotation marker '>'
        # t - the rest

        lines = [
            "Hello",
            "",
            # next line should be marked as splitter
            "_____________",
            "From: foo@bar.com",
            "Date: Wed, 16 May 2012 00:15:02 -0600",
            "",
            "> Hi",
            "",
            "Signature",
        ]
        self.assertEqual("tesssemet", text.mark_message_lines(lines))

        lines = [
            "Just testing the email reply",
            "",
            "Robert J Samson",
            "Sent from my iPhone",
            "",
            # all 3 next lines should be marked as splitters
            "On Nov 30, 2011, at 12:47 PM, Skapture <",
            (
                "416ffd3258d4d2fa4c85cfa4c44e1721d66e3e8f4"
                "@skapture-staging.mailgun.org>"
            ),
            "wrote:",
            "",
            "Tarmo Lehtpuu has posted the following message on",
        ]
        self.assertEqual("tettessset", text.mark_message_lines(lines))

    def test_process_marked_lines(self):
        # quotations and last message lines are mixed
        # consider all to be a last message
        markers = "tsemmtetm"
        lines = [str(i) for i in range(len(markers))]
        lines = [str(i) for i in range(len(markers))]

        self.assertEqual(lines, text.process_marked_lines(lines, markers))

        # no splitter => no markers
        markers = "tmm"
        lines = ["1", "2", "3"]
        self.assertEqual(["1", "2", "3"], text.process_marked_lines(lines, markers))

        # text after splitter without markers is quotation
        markers = "tst"
        lines = ["1", "2", "3"]
        self.assertEqual(["1"], text.process_marked_lines(lines, markers))

        # message + quotation + signature
        markers = "tsmt"
        lines = ["1", "2", "3", "4"]
        self.assertEqual(["1", "4"], text.process_marked_lines(lines, markers))

        # message + <quotation without markers> + nested quotation
        markers = "tstsmt"
        lines = ["1", "2", "3", "4", "5", "6"]
        self.assertEqual(["1"], text.process_marked_lines(lines, markers))

        # test links wrapped with paranthesis
        # link starts on the marker line
        markers = "tsmttem"
        lines = [
            "text",
            "splitter",
            ">View (http://example.com",
            "/abc",
            ")",
            "",
            "> quote",
        ]
        self.assertEqual(lines[:1], text.process_marked_lines(lines, markers))

        # link starts on the new line
        markers = "tmmmtm"
        lines = [
            "text",
            ">" ">",
            ">",
            "(http://example.com) >  ",
            "> life is short. (http://example.com)  ",
        ]
        self.assertEqual(lines[:1], text.process_marked_lines(lines, markers))

        # check all "inline" replies
        markers = "tsmtmtm"
        lines = [
            "text",
            "splitter",
            ">",
            "(http://example.com)",
            ">",
            "inline  reply",
            ">",
        ]
        self.assertEqual(lines, text.process_marked_lines(lines, markers))

        # inline reply with link not wrapped in paranthesis
        markers = "tsmtm"
        lines = [
            "text",
            "splitter",
            ">",
            "inline reply with link http://example.com",
            ">",
        ]
        self.assertEqual(lines, text.process_marked_lines(lines, markers))

        # inline reply with link wrapped in paranthesis
        markers = "tsmtm"
        lines = ["text", "splitter", ">", "inline  reply (http://example.com)", ">"]
        self.assertEqual(lines, text.process_marked_lines(lines, markers))

    def test_preprocess(self):
        msg = (
            "Hello\n"
            "See <http://google.com\n"
            "> for more\n"
            "information On Nov 30, 2011, at 12:47 PM, Somebody <\n"
            "416ffd3258d4d2fa4c85cfa4c44e1721d66e3e8f4\n"
            "@example.com>"
            "wrote:\n"
            "\n"
            "> Hi"
        )

        # test the link is rewritten
        # 'On <date> <person> wrote:' pattern starts from a new line
        prepared_msg = (
            "Hello\n"
            "See @@http://google.com\n"
            "@@ for more\n"
            "information\n"
            " On Nov 30, 2011, at 12:47 PM, Somebody <\n"
            "416ffd3258d4d2fa4c85cfa4c44e1721d66e3e8f4\n"
            "@example.com>"
            "wrote:\n"
            "\n"
            "> Hi"
        )
        self.assertEqual(prepared_msg, utils.preprocess(msg, "\n"))

        msg = """
> <http://teemcl.mailgun.org/u/**aD1mZmZiNGU5ODQwMDNkZWZlMTExNm**

> MxNjQ4Y2RmOTNlMCZyPXNlcmdleS5v**YnlraG92JTQwbWFpbGd1bmhxLmNvbS**

> Z0PSUyQSZkPWUwY2U<http://example.org/u/aD1mZmZiNGU5ODQwMDNkZWZlMTExNmMxNjQ4Y>
        """
        self.assertEqual(msg, utils.preprocess(msg, "\n"))

        # 'On <date> <person> wrote' shouldn't be spread across too many lines
        msg = (
            "Hello\n"
            "How are you? On Nov 30, 2011, at 12:47 PM,\n "
            "Example <\n"
            "416ffd3258d4d2fa4c85cfa4c44e1721d66e3e8f4\n"
            "@example.org>"
            "wrote:\n"
            "\n"
            "> Hi"
        )
        self.assertEqual(msg, utils.preprocess(msg, "\n"))

        msg = "Hello On Nov 30, smb wrote:\n" "Hi\n" "On Nov 29, smb wrote:\n" "hi"

        prepared_msg = (
            "Hello\n" " On Nov 30, smb wrote:\n" "Hi\n" "On Nov 29, smb wrote:\n" "hi"
        )

        self.assertEqual(prepared_msg, utils.preprocess(msg, "\n"))

    def test_preprocess_postprocess_2_links(self):
        msg_body = "<http://link1> <http://link2>"
        self.assertEqual(msg_body, text.extract_non_quoted_from_plain(msg_body))

    def test_feedback_below_left_unparsed(self):
        msg_body = """Please enter your feedback below. Thank you.

-------------------------------------
Enter Feedback Below
-------------------------------------

The user experience was unparallelled. Please continue production.
I'm sending payment to ensure
that this line is intact."""

        parsed = text.extract_non_quoted_from_plain(msg_body)
        self.assertEqual(msg_body, parsed)

    def test_pl_chars_emojis_and_quote(self):
        """
        The message contains every Polish diacritic, a row of emojis and a
        quoted Gmail block.  We expect:
            * cleaned body  – keeps all letters + emojis
            * quotation     – moved to *.plain_quote / .html_quote*
        """
        raw_bytes = get_email_as_bytes("quote_and_pl_characters.eml")
        mail = parse_mail_from_bytes(raw_bytes)
        parts = get_text(mail)
        plain = parts["content"]
        self.assertRegex(
            plain,
            r"Ąą.*Cć.*Eę.*Ńń.*Łł.*Żż.*Źź",
            msg="Polish diacritics missing from plain_content",
        )
        for emoji in ["👍", "😉", "🫡", "😃", "🤔", "🤣"]:
            self.assertIn(emoji, plain, f"{emoji} vanished from plain_content")
        self.assertNotIn(
            "Prosze o przesłanie załącznikow",
            plain,
            "Quoted text leaked into plain_content",
        )
        self.assertIn(
            "Prosze o przesłanie załącznikow",
            parts["quote"],
            "Quoted text not detected in plain_quote",
        )
        html = parts["html_content"]
        self.assertRegex(
            html,
            r"Ąą.*Cć.*Eę.*Ńń.*Łł.*Żż.*Źź",
            msg="Polish diacritics missing from plain_content",
        )
        for emoji in ["👍", "😉", "🫡", "😃", "🤔", "🤣"]:
            self.assertIn(emoji, html, f"{emoji} vanished from plain_content")
        self.assertNotIn(
            "Prosze o przesłanie załącznikow",
            html,
            "Quoted text leaked into plain_content",
        )
        self.assertIn(
            "Prosze o przesłanie załącznikow",
            parts["html_quote"],
            "Quoted text not detected in plain_quote",
        )

    def test_8bit_text_html(self):
        """
        Test that 8-bit text in HTML is correctly extracted.
        """
        raw_bytes = get_email_as_bytes("8bit_encoded.eml")
        mail = parse_mail_from_bytes(raw_bytes)
        parts = get_text(mail)
        plain = parts["content"]
        self.assertIn(
            "Dzień dobry\n\nW odpowiedzi na wniosek dotyczący udostępnienia",
            plain,
            "8-bit coded PL characters not found in plain_content",
        )
        html = parts["html_content"]
        self.assertIn(
            "<p>Dzień dobry</p><p>W odpowiedzi na wniosek dotyczący udostępnienia",
            html,
            "8-bit coded PL characters not found in plain_content",
        )

    def test_email_address_extraction(self):
        """
        Test that all expected email addresses are correctly extracted from the EML,
        and that no invalid (None or empty) addresses are included.
        """
        raw_bytes = get_email_as_bytes("address_extraction_test.eml")
        mail = parse_mail_from_bytes(raw_bytes)

        to_plus = get_to_plus(mail)

        # Check that all expected emails are present
        expected_emails = {
            "bob@example.com",
            "carol@example.net",
            "hidden@example.org",
            "delivery@example.com",
        }

        for expected in expected_emails:
            self.assertIn(
                expected,
                to_plus,
                f"Expected email address {expected} not found in to_plus result.",
            )

        # Check that there are no None or empty strings
        self.assertNotIn(None, to_plus, "None found in extracted email addresses")
        self.assertNotIn("", to_plus, "Empty string found in extracted email addresses")

    def test_valid_eml_from_header_is_parsed(self):
        """
        Regression test for empty 'from' list when parsing a real-world Polish EML.
        The message contains a valid RFC From: header and must yield a non-empty,
        normalized sender list.
        """
        raw_bytes = get_email_as_bytes(
            "Re Wniosek o informację dot. publikacji rejestru umów.eml"
        )
        body = serialize_mail(raw_bytes)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))

        from_list = manifest["headers"].get("from") or []
        self.assertTrue(from_list, "Expected non-empty 'from' list for attached EML")
        self.assertIn(
            "sekretariat@powiatpultuski.pl",
            from_list,
            "Expected sender address not found in parsed 'from' list",
        )

    def test_valid_eml_v2_from_header_is_parsed(self):
        """
        Regression test for empty 'from' list when parsing a real-world Polish EMLv2.
        The message contains a valid RFC From: header and must yield a non-empty,
        normalized sender list.
        """
        raw_bytes = get_email_as_bytes(
            "Przeczytano Wniosek o informację publiczną- dane schroniska.eml"
        )
        body = serialize_mail(raw_bytes)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))

        from_list = manifest["headers"].get("from") or []
        self.assertTrue(from_list, "Expected non-empty 'from' list for attached EML")
        self.assertIn(
            "kancelaria@uggrudziadz.local",
            from_list,
            "Expected sender address not found in parsed 'from' list",
        )

    def test_valid_eml_v3_from_header_is_parsed(self):
        """
        Regression test for from when parsing a real-world Polish EMLv3.
        The message contains a valid RFC From: header and must yield a non-empty,
        normalized sender list.
        """
        raw_bytes = get_email_as_bytes(
            "Odpowiedź na wniosek o udostępnienie informacji publicznej.eml"
        )
        body = serialize_mail(raw_bytes)
        body_map = {k: v for k, v in body}
        manifest = json.loads(body_map["manifest"][1].read().decode("utf-8"))

        from_list = manifest["headers"].get("from") or []
        self.assertTrue(from_list, "Expected non-empty 'from' list for attached EML")
        self.assertIn(
            "jpaderewski@terespol.pl",
            from_list,
            "Expected sender address not found in parsed 'from' list",
        )

    def test_outlook_forwarded_with_inline_images(self):
        """
        Real-world Outlook forward: reply text is separated from the quoted
        forward block, and inline images are surfaced as attachments.
        """
        raw = get_email_as_bytes("Fw_ CloudHosting Enterprise dla biznesu.eml")
        parts = serialize_mail(raw)
        manifest = json.loads(
            next(v for k, v in parts if k == "manifest")[1].read().decode("utf-8")
        )
        h = manifest["headers"]

        self.assertEqual("test.user@company.eu", h["from"][0])
        self.assertIn("test.user@gmail.com", h["to"])
        self.assertEqual("Fw: CloudHosting Enterprise dla biznesu", h["subject"])
        self.assertIsNone(h["auto_reply_type"])

        # three inline images treated as attachments
        self.assertEqual(3, manifest["files_count"])
        attachments = [(k, v) for k, v in parts if k == "attachment"]
        self.assertEqual(3, len(attachments))
        filenames = [v[0] for _, v in attachments]
        self.assertIn("attachment_0.jpg", filenames)

        # Outlook forward quote is detected; reply body is separated
        text = manifest["text"]
        self.assertIn("Pozdrawiam", text["content"])
        self.assertNotIn("Pozdrawiam", text["quote"])
        self.assertIn("nazwa.pl", text["quote"])


WEBHOOK = "http://webhook.test/"
BASE_ENV = {"IMAP_URL": "imap+ssl://user:pass@mail.test/", "WEBHOOK_URL": WEBHOOK}


def make_response(status_code, body=b""):
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    res = requests.Response()
    res.status_code = status_code
    res._content = body
    res.url = WEBHOOK
    return res


class TestConfig(unittest.TestCase):
    def test_full_imap_url(self):
        config = get_config(
            {
                "IMAP_URL": "imap+ssl://us%40er:p%40ss%3A@mail.test/"
                "?inbox=IN&error=ERR&success=OK&refused=REF",
                "WEBHOOK_URL": WEBHOOK,
            }
        )
        imap = config["imap"]
        self.assertEqual(imap["hostname"], "mail.test")
        self.assertEqual(imap["username"], "us@er")
        self.assertEqual(imap["password"], "p@ss:")
        self.assertEqual(imap["protocol"], "imap+ssl")
        self.assertIs(imap["transport"], imaplib.IMAP4_SSL)
        self.assertEqual(imap["port"], 993)
        self.assertEqual(imap["inbox"], "IN")
        self.assertEqual(imap["error"], "ERR")
        self.assertEqual(imap["success"], "OK")
        self.assertEqual(imap["refused"], "REF")
        self.assertEqual(config["webhook"], WEBHOOK)

    def test_defaults(self):
        config = get_config({"IMAP_URL": "imap://mail.test", "WEBHOOK_URL": WEBHOOK})
        imap = config["imap"]
        self.assertIsNone(imap["username"])
        self.assertIsNone(imap["password"])
        self.assertIs(imap["transport"], imaplib.IMAP4)
        self.assertEqual(imap["port"], 143)
        self.assertEqual(imap["inbox"], "INBOX")
        self.assertEqual(imap["error"], "ERROR")
        self.assertEqual(imap["success"], "SUCCESS")
        self.assertEqual(imap["refused"], "REFUSED")
        self.assertEqual(imap["on_success"], "move")
        self.assertFalse(config["compress_eml"])
        self.assertEqual(config["delay"], 60)
        self.assertIsNone(config["sentry_dsn"])

    def test_env_overrides(self):
        config = get_config(
            {
                **BASE_ENV,
                # Three S's: legacy spelling kept for backwards compatibility.
                "ON_SUCCESSS": "delete",
                "COMPRESS_EML": "true",
                "DELAY": "5",
                "SENTRY_DSN": "https://key@sentry.test/1",
            }
        )
        self.assertEqual(config["imap"]["on_success"], "delete")
        self.assertTrue(config["compress_eml"])
        self.assertEqual(config["delay"], 5)
        self.assertEqual(config["sentry_dsn"], "https://key@sentry.test/1")

    def test_correctly_spelled_on_success_is_ignored(self):
        config = get_config({**BASE_ENV, "ON_SUCCESS": "delete"})
        self.assertEqual(config["imap"]["on_success"], "move")

    def test_compress_eml_only_true_for_lowercase_true(self):
        for value in ("True", "1", "yes"):
            with self.subTest(value=value):
                config = get_config({**BASE_ENV, "COMPRESS_EML": value})
                self.assertFalse(config["compress_eml"])

    def test_unsupported_scheme_raises(self):
        with self.assertRaises(KeyError):
            get_config({"IMAP_URL": "pop3://mail.test", "WEBHOOK_URL": WEBHOOK})

    def test_missing_required_env_raises(self):
        with self.assertRaises(KeyError):
            get_config({"IMAP_URL": "imap://mail.test"})
        with self.assertRaises(KeyError):
            get_config({"WEBHOOK_URL": WEBHOOK})


class TestProcessMsg(unittest.TestCase):
    def setUp(self):
        self.config = get_config(BASE_ENV)
        self.client = MagicMock()
        self.client.fetch.return_value = get_email_as_bytes("html_only.eml")
        self.session = MagicMock()
        sentry_patcher = patch("daemon.sentry_sdk")
        self.sentry = sentry_patcher.start()
        self.addCleanup(sentry_patcher.stop)

    def process(self, response=None):
        if response is not None:
            self.session.post.return_value = response
        with redirect_stdout(io.StringIO()):
            daemon.process_msg(self.client, b"7", self.config, self.session)

    def assert_moved_to_error(self):
        self.client.move.assert_called_once_with(b"7", "ERROR")
        self.client.mark_delete.assert_not_called()
        self.sentry.capture_exception.assert_called_once()

    def test_posts_serialized_mail_to_webhook(self):
        self.process(make_response(200, {"status": "OK"}))
        self.client.fetch.assert_called_once_with(b"7")
        url = self.session.post.call_args.args[0]
        files = self.session.post.call_args.kwargs["files"]
        self.assertEqual(url, WEBHOOK)
        self.assertIn("manifest", [name for name, _ in files])
        self.assertIn("eml", [name for name, _ in files])

    def test_success_moves_to_success_folder(self):
        self.process(make_response(200, {"status": "OK"}))
        self.client.move.assert_called_once_with(b"7", "SUCCESS")
        self.client.mark_delete.assert_not_called()
        self.sentry.capture_exception.assert_not_called()

    def test_success_with_delete_marks_deleted(self):
        self.config["imap"]["on_success"] = "delete"
        self.process(make_response(200, {"status": "OK"}))
        self.client.mark_delete.assert_called_once_with(b"7")
        self.client.move.assert_not_called()

    def test_success_with_other_action_leaves_message(self):
        self.config["imap"]["on_success"] = "nothing"
        self.process(make_response(200, {"status": "OK"}))
        self.client.mark_delete.assert_not_called()
        self.client.move.assert_not_called()

    def test_refused_moves_to_refused_folder(self):
        self.process(make_response(422, {"status": "REFUSED", "reason": "spam"}))
        self.client.move.assert_called_once_with(b"7", "REFUSED")
        self.sentry.capture_exception.assert_not_called()

    def test_refused_without_folder_in_config_uses_default(self):
        del self.config["imap"]["refused"]
        self.process(make_response(400, {"status": "REFUSED"}))
        self.client.move.assert_called_once_with(b"7", "REFUSED")

    def test_client_error_without_refused_marker_moves_to_error(self):
        self.process(make_response(400, {"status": "INVALID"}))
        self.assert_moved_to_error()

    def test_client_error_with_non_json_body_moves_to_error(self):
        self.process(make_response(404, b"<html>Not Found</html>"))
        self.assert_moved_to_error()

    def test_client_error_with_json_list_moves_to_error(self):
        self.process(make_response(400, ["REFUSED"]))
        self.assert_moved_to_error()

    def test_server_error_moves_to_error(self):
        self.process(make_response(503, b"Service Unavailable"))
        self.assert_moved_to_error()

    def test_server_error_with_refused_marker_is_treated_as_refused(self):
        # Current behaviour: the refusal check is `status_code >= 400`,
        # so a 5xx carrying the REFUSED marker is also treated as refused.
        self.process(make_response(500, {"status": "REFUSED"}))
        self.client.move.assert_called_once_with(b"7", "REFUSED")
        self.sentry.capture_exception.assert_not_called()

    def test_success_with_non_json_body_moves_to_error(self):
        self.process(make_response(200, b"ok"))
        self.assert_moved_to_error()

    def test_network_error_moves_to_error(self):
        self.session.post.side_effect = requests.ConnectionError("down")
        self.process()
        self.assert_moved_to_error()

    def test_serialization_error_moves_to_error_without_posting(self):
        with patch("daemon.serialize_mail", side_effect=ValueError("bad mail")):
            self.process()
        self.session.post.assert_not_called()
        self.assert_moved_to_error()

    def test_compress_eml_setting_is_passed_to_serializer(self):
        self.config["compress_eml"] = True
        with patch("daemon.serialize_mail", return_value=[]) as serialize:
            self.process(make_response(200, {"status": "OK"}))
        serialize.assert_called_once_with(self.client.fetch.return_value, True)


class StopLoop(Exception):
    pass


class TestLoop(unittest.TestCase):
    def setUp(self):
        self.config = get_config({**BASE_ENV, "DELAY": "7"})
        self.session = MagicMock()
        for target in ("daemon.IMAPClient", "daemon.process_msg", "daemon.time"):
            patcher = patch(target)
            setattr(self, target.split(".")[1], patcher.start())
            self.addCleanup(patcher.stop)
        self.time.sleep.side_effect = StopLoop
        self.client = self.IMAPClient.return_value

    def run_loop(self):
        with redirect_stdout(io.StringIO()), self.assertRaises(StopLoop):
            daemon.loop(self.config, self.session)

    def test_processes_one_message_per_iteration_without_sleeping(self):
        self.client.get_mail_ids.side_effect = [[b"1", b"2"], [b"2"], []]
        self.run_loop()
        self.assertEqual(
            self.process_msg.call_args_list,
            [
                call(self.client, b"1", self.config, self.session, None),
                call(self.client, b"2", self.config, self.session, None),
            ],
        )
        self.assertEqual(self.IMAPClient.call_count, 3)
        self.assertEqual(self.client.expunge.call_count, 3)
        self.assertEqual(self.client.connection_close.call_count, 3)
        self.time.sleep.assert_called_once_with(7)

    def test_sleeps_when_inbox_empty(self):
        self.client.get_mail_ids.return_value = []
        self.run_loop()
        self.process_msg.assert_not_called()
        self.client.expunge.assert_called_once()
        self.client.connection_close.assert_called_once()
        self.time.sleep.assert_called_once_with(7)


class TestDaemonMain(unittest.TestCase):
    def setUp(self):
        for target in ("daemon.loop", "daemon.sentry_sdk"):
            patcher = patch(target)
            setattr(self, target.split(".")[1], patcher.start())
            self.addCleanup(patcher.stop)

    def run_main(self, env):
        out = io.StringIO()
        with patch.dict(os.environ, env, clear=True), redirect_stdout(out):
            daemon.main()
        return out.getvalue()

    def test_masks_password_in_printed_config(self):
        output = self.run_main(
            {"IMAP_URL": "imap://user:s3cret@mail.test/", "WEBHOOK_URL": WEBHOOK}
        )
        self.assertNotIn("s3cret", output)
        self.assertIn("********", output)
        config = self.loop.call_args.args[0]
        self.assertEqual(config["imap"]["password"], "s3cret")

    def test_without_sentry_runs_loop(self):
        self.run_main(BASE_ENV)
        self.sentry_sdk.init.assert_called_once_with(dsn=None, traces_sample_rate=1.0)
        self.loop.assert_called_once()
        self.assertIsInstance(self.loop.call_args.args[1], requests.Session)

    def test_with_sentry_reports_loop_crash(self):
        self.loop.side_effect = RuntimeError("boom")
        self.run_main({**BASE_ENV, "SENTRY_DSN": "https://key@sentry.test/1"})
        self.sentry_sdk.init.assert_called_once_with(
            dsn="https://key@sentry.test/1", traces_sample_rate=1.0
        )
        self.sentry_sdk.capture_exception.assert_called_once_with(self.loop.side_effect)

    def test_without_sentry_loop_crash_propagates(self):
        self.loop.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.run_main(BASE_ENV)


class TestIMAPClient(unittest.TestCase):
    def setUp(self):
        self.config = get_config(
            {
                "IMAP_URL": "imap+ssl://user:pass@mail.test/?inbox=IN",
                "WEBHOOK_URL": WEBHOOK,
            }
        )
        self.transport = MagicMock()
        self.config["imap"]["transport"] = self.transport
        self.imap = self.transport.return_value
        self.imap.login.return_value = ("OK", [b"Logged in"])
        self.imap.select.return_value = ("OK", [b"3"])
        self.imap.uid.return_value = ("OK", [None])

    def connect(self):
        with redirect_stdout(io.StringIO()):
            return IMAPClient(self.config)

    def call_quietly(self, func, *args):
        with redirect_stdout(io.StringIO()):
            return func(*args)

    # --- connecting -------------------------------------------------------

    def test_connects_logs_in_and_selects_inbox(self):
        client = self.connect()
        self.transport.assert_called_once_with(host="mail.test", port=993)
        self.imap.login.assert_called_once_with("user", "pass")
        self.imap.select.assert_called_once_with("IN")
        self.assertIs(client.client, self.imap)

    def test_skips_login_without_credentials(self):
        self.config["imap"]["username"] = None
        self.config["imap"]["password"] = None
        self.connect()
        self.imap.login.assert_not_called()
        self.imap.select.assert_called_once_with("IN")

    def test_skips_login_with_username_but_no_password(self):
        self.config["imap"]["password"] = None
        self.connect()
        self.imap.login.assert_not_called()

    def test_failed_login_raises(self):
        self.imap.login.return_value = ("NO", [b"Invalid credentials"])
        with self.assertRaisesRegex(Exception, "Unable to login"):
            self.connect()
        self.imap.select.assert_not_called()

    def test_failed_select_raises(self):
        self.imap.select.return_value = ("NO", [b"Mailbox doesn't exist"])
        with self.assertRaisesRegex(Exception, "Unable to select folder"):
            self.connect()

    def test_connection_error_propagates(self):
        self.transport.side_effect = ConnectionRefusedError
        with self.assertRaises(ConnectionRefusedError):
            self.connect()

    # --- reading ----------------------------------------------------------

    def test_get_mail_ids_returns_decoded_uids(self):
        client = self.connect()
        self.imap.uid.return_value = ("OK", [b"4 8 15"])
        self.assertEqual(client.get_mail_ids(), ["4", "8", "15"])
        self.imap.uid.assert_called_once_with("SEARCH", "ALL")

    def test_get_mail_ids_empty_inbox(self):
        client = self.connect()
        self.imap.uid.return_value = ("OK", [b""])
        self.assertEqual(client.get_mail_ids(), [])

    def test_get_mail_ids_failure_raises(self):
        client = self.connect()
        self.imap.uid.return_value = ("NO", [None])
        with self.assertRaisesRegex(Exception, "Search failed"):
            client.get_mail_ids()

    def test_fetch_returns_raw_message(self):
        client = self.connect()
        raw = b"Subject: hi\r\n\r\nbody"
        self.imap.uid.return_value = ("OK", [(b"8 (UID 8 RFC822 {24}", raw), b")"])
        self.assertEqual(client.fetch("8"), raw)
        self.imap.uid.assert_called_once_with("FETCH", "8:8 RFC822")

    def test_fetch_failure_raises(self):
        client = self.connect()
        self.imap.uid.return_value = ("NO", [None])
        with self.assertRaisesRegex(Exception, "Fetch failed"):
            client.fetch("8")

    # --- changing messages ------------------------------------------------

    def test_mark_delete_sets_deleted_flag(self):
        client = self.connect()
        self.call_quietly(client.mark_delete, "8")
        self.imap.uid.assert_called_once_with("STORE", "8", "+FLAGS", r"(\Deleted)")

    def test_mark_delete_failure_raises(self):
        client = self.connect()
        self.imap.uid.return_value = ("NO", [None])
        with self.assertRaisesRegex(Exception, "Failed to mark as deleted msg 8"):
            self.call_quietly(client.mark_delete, "8")

    def test_copy_copies_to_folder(self):
        client = self.connect()
        self.call_quietly(client.copy, "SUCCESS", "8")
        self.imap.uid.assert_called_once_with("COPY", "8", "SUCCESS")

    def test_copy_failure_raises(self):
        client = self.connect()
        self.imap.uid.return_value = ("NO", [b"[TRYCREATE] No such mailbox"])
        with self.assertRaisesRegex(Exception, "Failed to copy msg 8 to SUCCESS"):
            self.call_quietly(client.copy, "SUCCESS", "8")

    def test_move_copies_then_marks_deleted(self):
        client = self.connect()
        self.call_quietly(client.move, "8", "SUCCESS")
        self.assertEqual(
            self.imap.uid.call_args_list,
            [
                call("COPY", "8", "SUCCESS"),
                call("STORE", "8", "+FLAGS", r"(\Deleted)"),
            ],
        )
        self.imap.expunge.assert_not_called()

    def test_move_does_not_delete_when_copy_fails(self):
        client = self.connect()
        self.imap.uid.return_value = ("NO", [None])
        with self.assertRaisesRegex(Exception, "Failed to copy"):
            self.call_quietly(client.move, "8", "SUCCESS")
        self.imap.uid.assert_called_once_with("COPY", "8", "SUCCESS")

    # --- housekeeping -----------------------------------------------------

    def test_expunge(self):
        client = self.connect()
        client.expunge()
        self.imap.expunge.assert_called_once_with()

    def test_connection_close_closes_then_logs_out(self):
        client = self.connect()
        manager = MagicMock()
        manager.attach_mock(self.imap.close, "close")
        manager.attach_mock(self.imap.logout, "logout")
        self.call_quietly(client.connection_close)
        self.assertEqual(manager.mock_calls, [call.close(), call.logout()])


def make_mime(*parts, headers=None):
    """Build a raw multipart/mixed message from (part_headers, body) pairs."""
    boundary = "BOUNDARY"
    lines = [
        "From: Alice <alice@example.com>",
        "To: bob@example.com",
        "Subject: test",
        headers,
        "MIME-Version: 1.0",
        f'Content-Type: multipart/mixed; boundary="{boundary}"',
        "",
    ]
    for part_headers, body in parts:
        lines += [f"--{boundary}", part_headers, "", body]
    lines.append(f"--{boundary}--")
    return "\r\n".join(line for line in lines if line is not None).encode()


def make_simple(headers, body="Hello"):
    return (headers + "\r\n\r\n" + body).encode()


class TestValidateAndNormalize(unittest.TestCase):
    def test_empty_values(self):
        self.assertIsNone(mail_parser.validate_and_normalize(None))
        self.assertIsNone(mail_parser.validate_and_normalize(""))

    def test_strips_brackets_quotes_and_lowercases(self):
        for raw in (" <John.Doe@Example.COM> ", '"john.doe@example.com"'):
            with self.subTest(raw=raw):
                self.assertEqual(
                    mail_parser.validate_and_normalize(raw), "john.doe@example.com"
                )

    def test_internal_domain_accepted_by_fallback(self):
        self.assertEqual(
            mail_parser.validate_and_normalize("Admin@Intranet"), "admin@intranet"
        )

    def test_invalid_addresses_rejected(self):
        for raw in ("not an email", "a@b@c", "@example.com", "user@"):
            with self.subTest(raw=raw):
                self.assertIsNone(mail_parser.validate_and_normalize(raw))


class TestExtractEmails(unittest.TestCase):
    def test_empty(self):
        for source in (None, "", [], {}):
            with self.subTest(source=source):
                self.assertEqual(mail_parser.extract_emails(source), [])

    def test_name_email_tuples(self):
        source = [("A", "A@Example.com"), ("B", ""), ("C", "invalid")]
        self.assertEqual(mail_parser.extract_emails(source), ["a@example.com"])

    def test_list_of_dicts(self):
        source = [
            {"email": "a@example.com"},
            {"address": "b@example.com", "display_name": "B"},
            {},
            {"name": "no address"},
        ]
        self.assertEqual(
            mail_parser.extract_emails(source), ["a@example.com", "b@example.com"]
        )

    def test_single_dict(self):
        self.assertEqual(
            mail_parser.extract_emails({"name": "C", "email": "c@example.com"}),
            ["c@example.com"],
        )
        self.assertEqual(mail_parser.extract_emails({"name": "C"}), [])

    def test_header_string(self):
        self.assertEqual(
            mail_parser.extract_emails('"Doe, A" <a@example.com>, b@example.com'),
            ["a@example.com", "b@example.com"],
        )

    def test_unsupported_shapes_return_empty(self):
        # A plain list of address strings is not one of the supported shapes.
        self.assertEqual(mail_parser.extract_emails(["a@example.com"]), [])
        self.assertEqual(mail_parser.extract_emails(42), [])


class TestStrHeader(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(mail_parser._str_header(None), "")
        self.assertEqual(mail_parser._str_header(""), "")

    def test_decodes_rfc2047(self):
        encoded = "=?utf-8?q?Za=C5=BC=C3=B3=C5=82=C4=87?= =?iso-8859-2?b?vw==?="
        self.assertEqual(mail_parser._str_header(encoded), "Zażółćż")

    def test_unknown_charset_returns_raw_value(self):
        raw = "=?x-unknown?q?abc?="
        self.assertEqual(mail_parser._str_header(raw), raw)


class TestMailAdapterHeaders(unittest.TestCase):
    def test_reads_headers(self):
        mail = parse_mail_from_bytes(
            make_simple(
                "From: Alice <alice@example.com>\r\n"
                "To: bob@example.com, Carol <carol@example.com>\r\n"
                "Cc: dave@example.com\r\n"
                "Bcc: erin@example.com\r\n"
                "Delivered-To: inbox@example.com\r\n"
                "Subject: =?utf-8?q?Cze=C5=9B=C4=87?=\r\n"
                "Message-ID: <id@example.com>\r\n"
                "Auto-Submitted: auto-replied\r\n"
                "Date: Mon, 1 Jan 2024 10:00:00 +0100\r\n"
                "Received: from a by b for <frank@example.com>; Mon, 1 Jan 2024"
            )
        )
        self.assertEqual(mail._from, [("Alice", "alice@example.com")])
        self.assertEqual(len(mail.to), 2)
        self.assertEqual(mail.cc, [("", "dave@example.com")])
        self.assertEqual(mail.bcc, [("", "erin@example.com")])
        self.assertEqual(mail.delivered_to, [("", "inbox@example.com")])
        self.assertEqual(mail.subject, "Cześć")
        self.assertEqual(mail.message_id, "<id@example.com>")
        self.assertEqual(mail.auto_submitted, "auto-replied")
        self.assertEqual(mail.date.isoformat(), "2024-01-01T10:00:00+01:00")
        self.assertEqual(mail.received[0]["for"], "<frank@example.com>")
        self.assertEqual(mail.text_plain, ["Hello"])

    def test_missing_headers_have_empty_defaults(self):
        mail = parse_mail_from_bytes(make_simple("X-Nothing: here"))
        self.assertEqual(mail._from, [])
        self.assertEqual(mail.to, [])
        self.assertEqual(mail.subject, "")
        self.assertEqual(mail.message_id, "")
        self.assertIsNone(mail.date)
        self.assertEqual(mail.received, [])

    def test_date_without_timezone_is_naive(self):
        mail = parse_mail_from_bytes(make_simple("Date: 1 Jan 2024 10:00:00"))
        self.assertEqual(mail.date, datetime.datetime(2024, 1, 1, 10, 0))

    def test_unparseable_dates_become_none(self):
        for value in ("garbage", "Mon, 1 Jan 2024 25:61:00 +0000"):
            with self.subTest(value=value):
                mail = parse_mail_from_bytes(make_simple(f"Date: {value}"))
                self.assertIsNone(mail.date)

    def test_received_without_for_clause(self):
        mail = parse_mail_from_bytes(
            make_simple("Received: from a by b; Mon, 1 Jan 2024")
        )
        self.assertEqual(mail.received, [{"others": "from a by b; Mon, 1 Jan 2024"}])


class TestMailAdapterParts(unittest.TestCase):
    def test_text_and_html_parts(self):
        mail = parse_mail_from_bytes(
            make_mime(
                ("Content-Type: text/plain; charset=utf-8", "plain"),
                ("Content-Type: text/html; charset=utf-8", "<p>html</p>"),
            )
        )
        self.assertEqual(mail.text_plain, ["plain"])
        self.assertEqual(mail.text_html, ["<p>html</p>"])
        self.assertEqual(mail.attachments, [])

    def test_charset_decoding(self):
        mail = parse_mail_from_bytes(
            make_mime(
                (
                    "Content-Type: text/plain; charset=iso-8859-2\r\n"
                    "Content-Transfer-Encoding: base64",
                    "v7Y=",
                )
            )
        )
        self.assertEqual(mail.text_plain, ["żś"])

    def test_unknown_charset_falls_back_to_utf8(self):
        mail = parse_mail_from_bytes(
            make_mime(("Content-Type: text/plain; charset=x-unknown", "café"))
        )
        self.assertEqual(mail.text_plain, ["café"])

    def test_named_attachment_with_encoded_filename(self):
        mail = parse_mail_from_bytes(
            make_mime(
                ("Content-Type: text/plain", "body"),
                (
                    "Content-Type: application/pdf\r\n"
                    'Content-Disposition: attachment; filename="=?utf-8?q?'
                    'r=C3=B3=C5=BCa.pdf?="\r\n'
                    "Content-Transfer-Encoding: base64",
                    "JVBERg==",
                ),
            )
        )
        self.assertEqual(
            mail.attachments, [{"filename": "róża.pdf", "payload": b"%PDF"}]
        )
        self.assertEqual(mail.text_plain, ["body"])

    def test_inline_part_with_content_id_uses_it_as_filename(self):
        mail = parse_mail_from_bytes(
            make_mime(
                (
                    "Content-Type: image/png\r\nContent-ID: <logo@example.com>\r\n"
                    "Content-Transfer-Encoding: base64",
                    "iVBORw==",
                )
            )
        )
        self.assertEqual(mail.attachments[0]["filename"], "<logo@example.com>")
        self.assertEqual(mail.attachments[0]["payload"], b"\x89PNG")

    def test_text_part_with_content_id_stays_text(self):
        mail = parse_mail_from_bytes(
            make_mime(("Content-Type: text/html\r\nContent-ID: <x@y>", "<b>hi</b>"))
        )
        self.assertEqual(mail.attachments, [])
        self.assertEqual(mail.text_html, ["<b>hi</b>"])

    def test_rtf_part_becomes_attachment(self):
        for ctype in ("text/rtf", "application/rtf"):
            with self.subTest(ctype=ctype):
                mail = parse_mail_from_bytes(
                    make_mime((f"Content-Type: {ctype}", "{\\rtf1 hi}"))
                )
                self.assertEqual(len(mail.attachments), 1)
                self.assertRegex(
                    mail.attachments[0]["filename"], r"^[0-9a-f]{32}\.rtf$"
                )
                self.assertEqual(mail.text_plain, [])

    def test_unnamed_attachment_disposition_gets_txt_name(self):
        mail = parse_mail_from_bytes(
            make_mime(
                ("Content-Type: text/plain", "body"),
                ("Content-Type: text/plain\r\nContent-Disposition: attachment", "log"),
            )
        )
        self.assertEqual(mail.text_plain, ["body"])
        self.assertEqual(len(mail.attachments), 1)
        self.assertRegex(mail.attachments[0]["filename"], r"^[0-9a-f]{32}\.txt$")
        self.assertEqual(mail.attachments[0]["payload"], b"log")

    def test_unnamed_binary_part_is_ignored(self):
        mail = parse_mail_from_bytes(
            make_mime(("Content-Type: application/octet-stream", "data"))
        )
        self.assertEqual(mail.attachments, [])
        self.assertEqual(mail.text_plain, [])
        self.assertEqual(mail.text_html, [])


class TestMailParserHelpers(unittest.TestCase):
    def test_get_text_plain_only(self):
        mail = SimpleNamespace(text_html=[], text_plain=["Just text"])
        result = get_text(mail)
        self.assertEqual(result["content"], "Just text")
        self.assertEqual(result["html_content"], "")
        self.assertEqual(result["html_quote"], "")

    def test_get_text_empty_mail(self):
        result = get_text(SimpleNamespace(text_html=[], text_plain=[]))
        self.assertEqual(
            result, {"html_content": "", "content": "", "html_quote": "", "quote": ""}
        )

    def test_get_auto_reply_type(self):
        report = "multipart/report; report-type=disposition-notification"
        cases = [
            (report, "", "disposition-notification"),
            ("text/plain", "Auto-Replied", "vacation-reply"),
            ("text/plain", "auto-generated", None),
            ("text/plain", "", None),
        ]
        for content_type, auto_submitted, want in cases:
            with self.subTest(content_type=content_type, auto=auto_submitted):
                mail = SimpleNamespace(
                    content_type=content_type, auto_submitted=auto_submitted
                )
                self.assertEqual(mail_parser.get_auto_reply_type(mail), want)

    def test_get_to_plus_collects_all_recipients(self):
        mail = SimpleNamespace(
            to=[("", "To@example.com")],
            delivered_to=[("", "delivered@example.com")],
            cc=[("", "cc@example.com")],
            bcc=[("", "bcc@example.com")],
            received=[
                {"others": "by mx for other@example.com; date"},
                {"others": "x", "for": "<for@example.com>"},
                {"others": "no recipient here"},
            ],
        )
        self.assertEqual(
            sorted(get_to_plus(mail)),
            [
                "bcc@example.com",
                "cc@example.com",
                "delivered@example.com",
                "for@example.com",
                "other@example.com",
                "to@example.com",
            ],
        )

    def test_get_attachments_skips_unusable_payload(self):
        mail = SimpleNamespace(
            message_id="<m@example.com>",
            attachments=[
                {"filename": "bad.txt", "payload": "not bytes"},
                {"filename": "good.bin", "payload": b"\x00\x01"},
            ],
        )
        out = io.StringIO()
        with redirect_stdout(out):
            attachments = mail_parser.get_attachments(mail)
        self.assertEqual(len(attachments), 1)
        name, data, mime = attachments[0]
        self.assertEqual(
            (name, data.read(), mime),
            ("good.bin", b"\x00\x01", "application/octet-stream"),
        )
        self.assertIn("bad.txt", out.getvalue())

    def test_get_eml(self):
        raw = b"Subject: x\r\n\r\nbody"
        self.assertEqual(mail_parser.get_eml(raw, False), raw)
        self.assertEqual(gzip.decompress(mail_parser.get_eml(raw, True)), raw)

    def test_manifest_without_date(self):
        mail = parse_mail_from_bytes(make_simple("Subject: no date"))
        manifest = mail_parser.get_manifest(mail, False)
        self.assertEqual(manifest["headers"]["date"], [])
        self.assertEqual(manifest["version"], "v2")
        self.assertEqual(manifest["files_count"], 0)
        self.assertEqual(manifest["eml"], {"compressed": False})

    def test_serialize_mail_compressed(self):
        raw = make_mime(
            ("Content-Type: text/plain", "body"),
            (
                "Content-Type: application/pdf\r\n"
                'Content-Disposition: attachment; filename="a.pdf"',
                "pdf",
            ),
        )
        parts = serialize_mail(raw, compress_eml=True)
        self.assertEqual([name for name, _ in parts], ["manifest", "eml", "attachment"])
        manifest = json.loads(parts[0][1][1].read())
        self.assertTrue(manifest["eml"]["compressed"])
        self.assertEqual(manifest["file_names"], [{"filename": "a.pdf"}])
        eml_name, eml_data, eml_mime = parts[1][1]
        self.assertRegex(eml_name, r"^[0-9a-f]{32}\.eml\.gz$")
        self.assertEqual(eml_mime, "application/gzip")
        self.assertEqual(gzip.decompress(eml_data.read()), raw)
        self.assertEqual(parts[2][1][0], "a.pdf")

    def test_cli_prints_manifest(self):
        path = os.path.join(os.path.dirname(__file__), "mails", "html_only.eml")
        out = io.StringIO()
        with patch.object(sys, "argv", ["mail_parser.py", path]), redirect_stdout(out):
            runpy.run_path(mail_parser.__file__, run_name="__main__")
        manifest = json.loads(out.getvalue())
        self.assertEqual(manifest["version"], "v2")
        self.assertIn("headers", manifest)


if __name__ == "__main__":
    unittest.main(verbosity=2)
    # unittest.main(verbosity=2, defaultTest="TestMain.test_8bit_text_html")
