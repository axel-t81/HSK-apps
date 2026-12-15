import io
import json
import os
import smtplib
import socket
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from digestlib import cli
from digestlib.emailer import DeliveryNotSent, DeliveryUncertain, SMTPConfig, send_email
from digestlib.errors import SummaryError
from digestlib.http import FetchResponse
from digestlib.models import CollectionResult, Item
from digestlib.state import State
from digestlib.summarize import validate_translation

UTC = timezone.utc
NOW = datetime(2026, 12, 2, 1, 0, tzinfo=UTC)
CRLF = b"\r\n"
EHLO = b"250 fake ESMTP" + CRLF
OK = b"250 ok" + CRLF
GO = b"354 go ahead" + CRLF
ACCEPTED = b"250 queued as 1" + CRLF
BYE = b"221 bye" + CRLF
CONFIG = SMTPConfig(
    host="smtp.example", port=465, security="ssl", username="", password="",
    sender="from@example.com", recipient="to@example.com",
)


class FakeSocket:
    """The server side of an SMTP conversation: scripted replies, recorded commands."""

    def __init__(self, replies, drop_with=None, fail_send=None):
        self.inbox = io.BytesIO(replies)
        self.sent = bytearray()
        self.drop_with = drop_with
        self.fail_send = fail_send

    def readline(self, limit=-1):
        line = self.inbox.readline()
        if not line and self.drop_with is not None:
            raise self.drop_with
        return line

    def makefile(self, mode):
        return self

    def sendall(self, data):
        if self.fail_send and self.fail_send(bytes(data)):
            raise OSError("connection reset by peer")
        self.sent += data

    def close(self):
        pass


def scripted_smtp(replies, drop_with=None, fail_send=None):
    """Drive the real smtplib.SMTP class over a fake socket."""
    recorded = {}

    def factory(host, port, timeout=None, context=None):
        smtp = smtplib.SMTP()
        sock = FakeSocket(replies, drop_with, fail_send)
        smtp.sock = smtp.file = sock
        recorded["wire"] = sock.sent
        return smtp

    return factory, recorded


class UntrackedClient:
    """A client without data()/send(), so body transmission cannot be observed."""

    def __init__(self, host, port, timeout=None, context=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        return 220, b"ready"


class DeliveryClassificationTests(unittest.TestCase):
    def send(self, factory):
        return send_email(CONFIG, "Subject", "plain body", "<p>html body</p>", smtp_factory=factory)

    def test_accepted_message_is_transmitted_intact_exactly_once(self):
        factory, recorded = scripted_smtp(EHLO + OK + OK + GO + ACCEPTED + BYE)

        self.send(factory)

        # The real client sends lowercase envelope commands and no CRLF after QUIT.
        wire = bytes(recorded["wire"]).lower()
        for command in (
            b"ehlo ", b"mail from:<from@example.com>", b"rcpt to:<to@example.com>", b"data\r\n",
        ):
            self.assertEqual(1, wire.count(command), command)
        self.assertEqual(1, wire.count(b"plain body"))
        self.assertEqual(1, wire.count(b"\r\n.\r\n"))
        self.assertTrue(wire.endswith(b"quit\r\n"))

    def test_refusal_before_the_body_is_definitely_not_sent(self):
        cases = {
            "sender refused": EHLO + b"550 sender refused" + CRLF + OK,
            "recipient refused": EHLO + OK + b"550 no such user" + CRLF + OK,
            "data command refused": EHLO + OK + OK + b"554 no" + CRLF + OK,
            "body refused with a temporary error": EHLO + OK + OK + GO + b"451 later" + CRLF + OK,
        }
        for name, replies in cases.items():
            with self.subTest(name=name):
                factory, recorded = scripted_smtp(replies)
                with self.assertRaises(DeliveryNotSent) as raised:
                    self.send(factory)
                self.assertIn("SMTP", raised.exception.cause)
                if name != "body refused with a temporary error":
                    self.assertNotIn(b"plain body", bytes(recorded["wire"]))

    def test_silence_after_the_body_was_sent_is_uncertain(self):
        factory, recorded = scripted_smtp(EHLO + OK + OK + GO)

        with self.assertRaises(DeliveryUncertain) as raised:
            self.send(factory)

        self.assertIn(b"plain body", bytes(recorded["wire"]))
        self.assertIn("SMTPServerDisconnected", raised.exception.cause)

    def test_failure_after_acceptance_does_not_undo_a_delivered_message(self):
        # The connection breaks on QUIT, after the server already accepted the message.
        factory, recorded = scripted_smtp(
            EHLO + OK + OK + GO + ACCEPTED, fail_send=lambda payload: payload.startswith(b"quit"),
        )

        self.send(factory)

        self.assertIn(b"plain body", bytes(recorded["wire"]))

    def test_connection_break_before_the_body_is_not_treated_as_delivered(self):
        factory, recorded = scripted_smtp(
            EHLO + OK + OK, fail_send=lambda payload: payload.startswith(b"data"),
        )

        with self.assertRaises(DeliveryNotSent):
            self.send(factory)

        self.assertNotIn(b"plain body", bytes(recorded["wire"]))

    def test_silence_before_data_is_accepted_is_definitely_not_sent(self):
        # The DATA command went out, but the server never replied 354, so no body was sent.
        factory, recorded = scripted_smtp(EHLO + OK + OK, drop_with=TimeoutError("timed out"))

        with self.assertRaises(DeliveryNotSent):
            self.send(factory)

        self.assertNotIn(b"plain body", bytes(recorded["wire"]))

    def test_failures_before_the_body_are_definitely_not_sent(self):
        class RefusingLogin(UntrackedClient):
            def login(self, username, password):
                raise smtplib.SMTPAuthenticationError(535, b"bad credentials")

        with self.assertRaises(DeliveryNotSent) as refused:
            send_email(
                SMTPConfig("smtp.example", 587, "starttls", "user@example.com", "secret-password",
                           "from@example.com", "to@example.com"),
                "Subject", "plain", "<p>plain</p>", smtp_factory=RefusingLogin,
            )
        self.assertIn("SMTPAuthenticationError", refused.exception.cause)
        self.assertNotIn("secret-password", refused.exception.cause)

        def unreachable(host, port, timeout=None, context=None):
            raise socket.gaierror(8, "nodename nor servname provided, or not known")

        with self.assertRaises(DeliveryNotSent) as unresolved:
            self.send(unreachable)
        self.assertIn("gaierror", unresolved.exception.cause)

    def test_unobservable_failure_inside_the_body_step_is_treated_as_uncertain(self):
        class DroppingMidway(UntrackedClient):
            def send_message(self, message):
                raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

        with self.assertRaises(DeliveryUncertain):
            self.send(DroppingMidway)


SOURCE_URL = "https://example.cn/list/"
SMTP_ENVIRONMENT = {
    "DIGEST_SMTP_HOST": "smtp.example.com",
    "DIGEST_EMAIL_FROM": "from@example.com",
    "DIGEST_EMAIL_TO": "to@example.com",
}


def listing(*entries):
    rows = "".join(
        f"<li><a href='/2026/t{slug}.html'>{title}</a>{date}</li>" for slug, title, date in entries
    )
    return f"<ul>{rows}</ul>".encode()


FIRST_ITEM = ("one", "代理记账机构纳税申报新指引", "2026-12-01")
SECOND_ITEM = ("two", "代理记账机构纳税申报再指引", "2026-12-02")


class FakeFetcher:
    page = b"<ul></ul>"

    def __init__(self, state):
        pass

    def fetch(self, url, hosts):
        return FetchResponse(url, 200, self.page)


class FakeClient:
    def __init__(self, state):
        pass

    def generate(self, system, user, purpose):
        payload = json.loads(user)
        if purpose == "simplified-chinese-translation":
            english = payload["english_digest"]
            return "zh", json.dumps({
                "headline": "代理记账申报指引",
                "developments": [{
                    "title": "新的申报指引",
                    "summary": "列表介绍了代理记账机构的纳税申报指引内容。",
                    "connection": "小企业依靠准确的账簿记录来完成这次的纳税申报。",
                    "source_ids": development["source_ids"],
                } for development in english["developments"]],
                "pulse": [], "learning_resource": None,
            })
        return "en", json.dumps({
            "headline": "Bookkeeping and filing update",
            "developments": [{
                "title": "New taxpayer guidance",
                "summary": "The listing introduces bookkeeping and tax filing guidance.",
                "connection": "A small business relies on accurate books to prepare the filing.",
                "source_ids": [item["id"] for item in payload["items"]],
            }],
            "pulse": [], "learning_resource": None,
        })

    def commit(self, cache_key, content):
        pass


class ForbidUse:
    def __init__(self, *args, **kwargs):
        raise AssertionError("the saved digest must be retried without collecting or calling the model")


class DeliveryPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "data").mkdir()
        config = {
            "version": 1,
            "keywords": {"bookkeeping": ["代理记账"], "tax": ["纳税申报"]},
            "sources": [{
                "id": "test_source", "name": "Test official", "type": "html_listing",
                "url": SOURCE_URL, "allowed_hosts": ["example.cn"], "category": "official",
                "language": "zh", "item_selector": "li", "url_pattern": r"/t[^/]+\.html$",
                "fetch_detail": False,
            }],
        }
        (self.root / "data" / "sources.json").write_text(json.dumps(config), encoding="utf-8")
        self.database = self.root / "build" / "state.sqlite3"

    def run_cli(self, arguments, page, delivery, expect_failure=False):
        FakeFetcher.page = page
        stdout, stderr = io.StringIO(), io.StringIO()
        patches = (
            mock.patch.object(cli, "Fetcher", FakeFetcher),
            mock.patch.object(cli, "OpenAICompatibleClient", FakeClient),
            mock.patch.object(cli, "utc_now", return_value=NOW),
            mock.patch.dict(os.environ, SMTP_ENVIRONMENT),
            mock.patch.object(cli, "send_email", new=delivery),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        if expect_failure:
            with redirect_stdout(stdout), redirect_stderr(stderr), \
                    self.assertRaises(SystemExit) as raised:
                cli.main(arguments, root=self.root)
            self.assertEqual(1, raised.exception.code)
        else:
            with redirect_stdout(stdout), redirect_stderr(stderr):
                cli.main(arguments, root=self.root)
        return stdout.getvalue(), stderr.getvalue()

    def run_status(self, run_date):
        with State(self.database) as state:
            return state.get_run(run_date)["status"]

    def processed_dates(self):
        with State(self.database) as state:
            return {
                row["url"]: row["processed_at"]
                for row in state.connection.execute("SELECT url, processed_at FROM items")
            }

    def test_definite_failure_is_recorded_and_its_items_released(self):
        delivery = mock.Mock(side_effect=DeliveryNotSent("gaierror: [8] nodename nor servname provided"))

        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM), delivery, expect_failure=True,
        )

        self.assertIn("so it was not sent (gaierror: [8] nodename nor servname provided)", stderr)
        self.assertIn("Later runs are not blocked", stderr)
        self.assertEqual("failed", self.run_status("2026-12-01"))
        self.assertEqual({"https://example.cn/2026/tone.html": None}, self.processed_dates())
        with State(self.database) as state:
            self.assertEqual([], state.get_pending_runs())

    def test_released_items_reach_the_reader_in_the_next_digest(self):
        self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )

        _, stderr = self.run_cli(["send", "--date", "2026-12-02"], listing(FIRST_ITEM, SECOND_ITEM), mock.Mock())

        self.assertEqual("", stderr)
        self.assertEqual("sent", self.run_status("2026-12-02"))
        text = (self.root / "build" / "digests" / "2026-12-02.txt").read_text(encoding="utf-8")
        self.assertIn("代理记账机构纳税申报新指引", text)
        self.assertIn("代理记账机构纳税申报再指引", text)
        self.assertTrue(all(self.processed_dates().values()))

    def test_uncertain_delivery_is_disclosed_and_never_stops_later_days(self):
        # The first delivery is uncertain; the next day's delivery succeeds.
        delivery = mock.Mock(side_effect=[
            DeliveryUncertain("SMTPServerDisconnected: Connection unexpectedly closed"), None,
        ])
        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM), delivery, expect_failure=True,
        )
        self.assertIn("outcome is uncertain (SMTPServerDisconnected: Connection unexpectedly closed)", stderr)
        self.assertEqual("sending", self.run_status("2026-12-01"))
        self.assertEqual(1, delivery.call_count)

        # The same date still refuses to send again until a person resolves it.
        _, stderr = self.run_cli(["send", "--date", "2026-12-01"], listing(FIRST_ITEM), delivery, expect_failure=True)
        self.assertIn("An uncertain delivery exists for 2026-12-01", stderr)
        self.assertEqual(1, delivery.call_count)

        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-02"], listing(SECOND_ITEM), delivery,
        )
        self.assertEqual("", stderr)
        self.assertEqual(2, delivery.call_count)
        self.assertEqual("sent", self.run_status("2026-12-02"))
        self.assertEqual("sending", self.run_status("2026-12-01"))
        text = (self.root / "build" / "digests" / "2026-12-02.txt").read_text(encoding="utf-8")
        self.assertIn("Delivery of the 2026-12-01 digest is unresolved", text)
        self.assertIn("send --date 2026-12-01 --mark-sent", text)

    def test_failed_digest_is_retried_without_collecting_or_calling_the_model(self):
        self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )
        delivery = mock.Mock()
        stdout = io.StringIO()
        with mock.patch.object(cli, "Fetcher", ForbidUse), \
                mock.patch.object(cli, "OpenAICompatibleClient", ForbidUse), \
                mock.patch.object(cli, "send_email", new=delivery), \
                mock.patch.dict(os.environ, SMTP_ENVIRONMENT), redirect_stdout(stdout):
            cli.main(["send", "--date", "2026-12-01"], root=self.root)

        self.assertEqual(1, delivery.call_count)
        self.assertIn("Bookkeeping and filing update", delivery.call_args.args[1])
        self.assertIn("retrying it without collecting again", stdout.getvalue())
        self.assertEqual("sent", self.run_status("2026-12-01"))
        self.assertTrue(all(self.processed_dates().values()))

    def test_marking_a_failed_digest_as_delivered_keeps_its_items_consumed(self):
        self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )
        self.assertEqual({"https://example.cn/2026/tone.html": None}, self.processed_dates())

        with redirect_stdout(io.StringIO()):
            cli.main(["send", "--date", "2026-12-01", "--mark-sent"], root=self.root)

        self.assertEqual("sent", self.run_status("2026-12-01"))
        self.assertTrue(all(self.processed_dates().values()))

    def test_failed_resend_cannot_downgrade_a_digest_that_was_delivered(self):
        self.run_cli(["send", "--date", "2026-12-01"], listing(FIRST_ITEM), mock.Mock())

        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-01", "--force"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )

        self.assertEqual("sent", self.run_status("2026-12-01"))
        self.assertTrue(all(self.processed_dates().values()))
        self.assertIn("--force' to retry the saved digest", stderr)
        self.assertNotIn("available again for later digests", stderr)

    def test_retry_reserves_sending_before_smtp_and_stays_unresolved_if_uncertain(self):
        self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )
        observed = {}

        def uncertain_retry(*args, **kwargs):
            with State(self.database) as state:
                observed["status"] = state.get_run("2026-12-01")["status"]
                observed["processed"] = state.connection.execute(
                    "SELECT processed_at FROM items WHERE url = ?",
                    ("https://example.cn/2026/tone.html",),
                ).fetchone()[0]
            raise DeliveryUncertain("SMTPServerDisconnected: Connection unexpectedly closed")

        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=uncertain_retry), expect_failure=True,
        )

        self.assertEqual("sending", observed["status"])
        self.assertIsNotNone(observed["processed"])
        self.assertIn("outcome is uncertain", stderr)
        self.assertEqual("sending", self.run_status("2026-12-01"))
        self.assertTrue(all(self.processed_dates().values()))
        # The uncertain retry must not leave the date safely retryable again.
        delivery = mock.Mock()
        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM), delivery, expect_failure=True,
        )
        self.assertIn("An uncertain delivery exists for 2026-12-01", stderr)
        self.assertEqual(0, delivery.call_count)

    def test_force_retry_of_uncertain_delivery_keeps_it_unresolved_on_refusal(self):
        self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryUncertain("SMTPServerDisconnected: Connection unexpectedly closed")),
            expect_failure=True,
        )

        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-01", "--force"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )

        self.assertEqual("sending", self.run_status("2026-12-01"))
        self.assertTrue(all(self.processed_dates().values()))
        self.assertIn("remains unresolved", stderr)

    def test_retry_releases_only_items_not_delivered_by_later_digest(self):
        self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM, SECOND_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )
        self.run_cli(["send", "--date", "2026-12-02"], listing(FIRST_ITEM), mock.Mock())
        first_url = "https://example.cn/2026/tone.html"
        second_url = "https://example.cn/2026/ttwo.html"
        dates = self.processed_dates()
        self.assertIsNotNone(dates[first_url])
        self.assertIsNone(dates[second_url])

        self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=DeliveryNotSent("TimeoutError: timed out")), expect_failure=True,
        )

        dates = self.processed_dates()
        self.assertIsNotNone(dates[first_url])
        self.assertIsNone(dates[second_url])

    def test_unclassified_smtp_error_stays_uncertain(self):
        _, stderr = self.run_cli(
            ["send", "--date", "2026-12-01"], listing(FIRST_ITEM),
            mock.Mock(side_effect=smtplib.SMTPException("timeout")), expect_failure=True,
        )

        self.assertIn("outcome is uncertain (SMTPException: timeout)", stderr)
        self.assertEqual("sending", self.run_status("2026-12-01"))

    def test_resolution_flags_still_require_a_saved_digest(self):
        for flags in (["--force"], ["--mark-sent"]):
            with self.subTest(flags=flags):
                delivery = mock.Mock()
                _, stderr = self.run_cli(
                    ["send", "--date", "2026-12-03", *flags], listing(FIRST_ITEM), delivery, expect_failure=True,
                )
                self.assertIn("No saved delivery exists for 2026-12-03", stderr)
                self.assertEqual(0, delivery.call_count)

    def test_unresolved_deliveries_lead_the_notes_and_stay_bounded(self):
        notes = cli.collection_notes(
            CollectionResult([], [], {"source": "HTTP 502"}, ["a collection warning"]),
            [], ["2026-11-30", "2026-12-01"],
        )

        self.assertTrue(notes[0].startswith("Delivery of the 2026-11-30 digest is unresolved"))
        self.assertTrue(notes[1].startswith("Delivery of the 2026-12-01 digest is unresolved"))
        self.assertEqual("source: HTTP 502", notes[2])
        self.assertTrue(all(len(note) <= 240 for note in notes))
        self.assertEqual(
            [], cli.collection_notes(CollectionResult([], [], {}, []), [])
        )


OFFICIAL = Item(
    source_id="sta_tax_news", source_name="国家税务总局 · 税务新闻", category="official", language="zh",
    title="服务“上云端” 体验再焕新",
    url="https://www.chinatax.gov.cn/chinatax/n810219/n810724/c5253738/content.html",
)

# The English that was generated on 2026-11-29 and whose translation was then rejected.
NOVEMBER_29_ENGLISH = {
    "headline": "STA account details remote tax help",
    "developments": [{
        "title": "Virtual windows cut cross-region filing travel",
        "summary": (
            "The STA account says remote virtual windows, rolled out from May 2024 without changing "
            "the enforcement subject, data authority or handling process, let taxpayers handle "
            "cross-region matters online. A Jiangxi construction company with projects in nine "
            "provinces uploaded documents and had multiple local tax offices check them in one "
            "online session, finishing all matters in under three hours; cumulative cross-region "
            "handling reached 4.32 million taxpayer-times by October 2026."
        ),
        "connection": (
            "For businesses with projects in several places and bookkeepers serving them, this "
            "reduces travel and coordination costs; document preparation and multi-office "
            "communication become part of the compliance workflow."
        ),
        "source_ids": [OFFICIAL.id],
    }],
    "pulse": [],
    "learning_resource": None,
}
NOVEMBER_29_CHINESE = {
    "headline": "官方账号详述远程税务协助",
    "developments": [{
        "title": "虚拟窗口减少跨区域申报奔波",
        "summary": (
            "该官方账号称，远程虚拟窗口自2024年5月起推行，不改变执法主体、数据权限和办理流程，"
            "让纳税人在线办理跨区域事项。一家在九个省市有项目的江西建筑企业上传资料后，"
            "多地税务机关在同一次在线会话中完成核对，不到三个小时就办结了全部事项；"
            "截至2026年10月，跨区域办理量累计已达432万人次。"
        ),
        "connection": (
            "对于在多地有项目的企业及服务它们的记账人员，这减少了差旅和协调成本；"
            "资料准备和与多地税务机关沟通成为合规工作流程的一部分。"
        ),
        "source_ids": [OFFICIAL.id],
    }],
    "pulse": [],
    "learning_resource": None,
}

# The learning brief generated on 2026-11-30 and its rejected translation.
NOVEMBER_30_ENGLISH = {
    "headline": "Learning brief: Remote tax-service channels for filing help",
    "developments": [],
    "pulse": [],
    "learning_resource": {
        "title": "Interactive tax services: screen sharing and remote assistance",
        "description": (
            "A beginner can learn how tax authorities describe 征纳互动服务: taxpayers may use screen "
            "sharing to correct a VAT return, move from chatbot to human help, and use a remote "
            "virtual window for cross-province matters. It does not set out taxpayer obligations."
        ),
        "source_id": OFFICIAL.id,
    },
}
NOVEMBER_30_CHINESE = {
    "headline": "学习简报：用于申报协助的远程税务服务渠道",
    "developments": [],
    "pulse": [],
    "learning_resource": {
        "title": "互动式税务服务：屏幕共享与远程协助",
        "description": (
            "初学者可以了解税务机关如何描述征纳互动服务：纳税人可以通过屏幕共享更正增值税申报表，"
            "从智能机器人转向人工帮助，并使用远程虚拟窗口办理跨省事项。它并未列出纳税人的义务。"
        ),
        "source_id": OFFICIAL.id,
    },
}


def single_development(summary, title, connection, headline="Interest and filing rules"):
    return {
        "headline": headline,
        "developments": [{
            "title": title, "summary": summary, "connection": connection, "source_ids": [OFFICIAL.id],
        }],
        "pulse": [],
        "learning_resource": None,
    }


class TranslationCaveatTests(unittest.TestCase):
    def rejected(self, english, chinese):
        with self.assertRaises(SummaryError) as raised:
            validate_translation(english, chinese, [OFFICIAL])
        return str(raised.exception)

    def test_month_may_is_not_mistaken_for_a_dropped_hedge(self):
        self.assertEqual(
            NOVEMBER_29_CHINESE, validate_translation(NOVEMBER_29_ENGLISH, NOVEMBER_29_CHINESE, [OFFICIAL])
        )

    def test_permission_may_translated_as_可以_is_accepted(self):
        self.assertEqual(
            NOVEMBER_30_CHINESE, validate_translation(NOVEMBER_30_ENGLISH, NOVEMBER_30_CHINESE, [OFFICIAL])
        )

    def test_genuinely_dropped_limits_are_still_rejected_and_name_the_trigger(self):
        connection = "Bookkeepers should keep complete evidence of the agreed loan terms."
        chinese_connection = "记账人员应当完整保留双方约定的条款证据。"
        cases = (
            ("uncertainty", "The tax office may adjust the interest charged on a related-party loan.",
             "Interest adjustment", "税务机关将对关联方贷款的利息进行调整。", "利息调整"),
            ("negation", "The reduced rate does not apply to every small business.",
             "Rate scope", "优惠税率适用于所有的小微企业。", "税率范围"),
            ("only/just limitation", "Only firms with verified records may claim the deduction.",
             "Deduction scope", "所有企业均可以申请该项扣除。", "扣除范围"),
        )
        for label, english_summary, english_title, chinese_summary, chinese_title in cases:
            with self.subTest(label=label):
                english = single_development(english_summary, english_title, connection)
                chinese = single_development(
                    chinese_summary, chinese_title, chinese_connection, headline="利息与申报规则",
                )
                message = self.rejected(english, chinese)
                self.assertIn(f"may have dropped {label}", message)
                self.assertIn("English '", message)

    def test_common_chinese_wording_for_these_limits_is_accepted(self):
        connection = "记账人员应当完整保留双方约定的条款证据。"
        accepted = (
            ("The tax office may adjust the interest charged on a related-party loan.",
             "税务机关可以对关联方贷款的利息进行调整。", "利息调整"),
            ("The reduced rate does not apply to every small business.",
             "优惠税率并非适用于所有的小微企业。", "税率范围"),
            ("The window is only 20 minutes long for each taxpayer request.",
             "每个纳税人申请的处理窗口不过20分钟。", "处理窗口"),
        )
        for english_summary, chinese_summary, title in accepted:
            with self.subTest(chinese=chinese_summary):
                english = single_development(english_summary, title, connection)
                chinese = single_development(
                    chinese_summary, title, connection, headline="利息与申报规则",
                )
                self.assertEqual(chinese, validate_translation(english, chinese, [OFFICIAL]))

    def test_number_mismatch_reports_what_differs(self):
        english = single_development(
            "The threshold is 5 million yuan and registration is due within 10 working days.",
            "Threshold", "记账人员应当完整保留双方约定的条款证据。",
        )
        chinese = single_development(
            "门槛为500万元，应当在5个工作日内办理登记。", "登记门槛",
            "记账人员应当完整保留双方约定的条款证据。", headline="利息与申报规则",
        )
        message = self.rejected(english, chinese)
        self.assertIn("changed numbers in developments[0].summary", message)
        self.assertIn("English-only ['10']", message)
        self.assertIn("Chinese-only ['5']", message)

    def test_unrelated_ke_compounds_do_not_satisfy_the_hedge_check(self):
        english = single_development(
            "The tax office may adjust the interest charged on a related-party loan.",
            "Interest adjustment", "记账人员应当完整保留双方约定的条款证据。",
        )
        connection = "记账人员应当完整保留双方约定的条款证据。"
        for phrase in ("该规定可靠。", "由此可见其严格。", "这一做法得到认可。", "可是并未说明理由。"):
            with self.subTest(phrase=phrase):
                chinese = single_development(
                    f"税务机关将调整关联方贷款的利息，{phrase}", "利息调整", connection,
                    headline="利息与申报规则",
                )
                message = self.rejected(english, chinese)
                self.assertIn("may have dropped uncertainty", message)

    def test_standalone_modal_ke_is_still_accepted_for_may(self):
        english = single_development(
            "The tax office may adjust the interest charged on a related-party loan.",
            "Interest adjustment", "记账人员应当完整保留双方约定的条款证据。",
        )
        connection = "记账人员应当完整保留双方约定的条款证据。"
        for phrase in (
            "税务机关可调整关联方贷款的利息。",
            "税务机关可以调整关联方贷款的利息。",
            "税务机关有权调整关联方贷款的利息。",
            "税务机关能调整关联方贷款的利息。",
        ):
            with self.subTest(phrase=phrase):
                chinese = single_development(phrase, "利息调整", connection, headline="利息与申报规则")
                self.assertEqual(chinese, validate_translation(english, chinese, [OFFICIAL]))

    def test_non_modal_neng_compounds_do_not_satisfy_the_hedge_check(self):
        english = single_development(
            "The tax office may adjust the interest charged on a related-party loan.",
            "Interest adjustment", "记账人员应当完整保留双方约定的条款证据。",
        )
        connection = "记账人员应当完整保留双方约定的条款证据。"
        for phrase in ("这项功能很重要。", "该部门职能有所调整。", "企业产能有所提升。"):
            with self.subTest(phrase=phrase):
                chinese = single_development(
                    f"税务机关将调整关联方贷款的利息，{phrase}", "利息调整", connection,
                    headline="利息与申报规则",
                )
                message = self.rejected(english, chinese)
                self.assertIn("may have dropped uncertainty", message)

    def test_numbered_abbreviation_is_not_mistaken_for_negation(self):
        english = single_development(
            "Citing STA Announcement 2026 No. 2, registration is due within 10 working days.",
            "Registration deadline", "记账人员应当完整保留双方约定的条款证据。",
        )
        chinese = single_development(
            "根据国家税务总局公告2026年第2号，应在10个工作日内办理登记。", "登记期限",
            "记账人员应当完整保留双方约定的条款证据。", headline="登记与申报规则",
        )
        self.assertEqual(chinese, validate_translation(english, chinese, [OFFICIAL]))

    def test_cannot_is_treated_as_negation(self):
        english = single_development(
            "The fee cannot be refunded once the filing is submitted.",
            "Fee refund", "记账人员应当完整保留双方约定的条款证据。",
        )
        chinese = single_development(
            "申报提交后，该费用可以退还。", "费用退还",
            "记账人员应当完整保留双方约定的条款证据。", headline="费用与登记规则",
        )
        message = self.rejected(english, chinese)
        self.assertIn("may have dropped negation", message)


if __name__ == "__main__":
    unittest.main()
