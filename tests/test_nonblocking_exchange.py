"""Offline regressions for Exchange worker admission, deadlines, and read queries."""

import asyncio
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
import logging
import subprocess
import sys
from textwrap import dedent
from time import monotonic
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock

import pytest
from exchangelib.errors import ErrorAccessDenied, ErrorServerBusy, RateLimitError, UnauthorizedError

from src.config import Settings
from src.ews_client import DeadlineAwareRetryPolicy, EWSClient
from src.ews_workers import tool_deadline
from src.exceptions import ExchangeThrottledError, ToolExecutionError, ToolTimeoutError
from src.main import EWSMCPServer
from src.middleware.circuit_breaker import CircuitBreaker
from src.middleware import logging as logging_config
from src.openapi_adapter import OpenAPIAdapter
from src.tools import base
from src.tools.base import BaseTool
from src.tools.calendar_tools import GetCalendarTool
from src.tools.contact_intelligence_tools import AnalyzeContactsTool
from src.tools.email_tools import SearchEmailsTool, SendEmailTool
from src.utils import redact_error_message


@pytest.fixture
def make_tool(monkeypatch):
    logs = Mock()
    breaker = CircuitBreaker()
    monkeypatch.setattr(base, "get_logger", lambda: logs)
    monkeypatch.setattr(base, "get_circuit_breaker", lambda: breaker)

    def make(tool_class, *, workers=2, deadline=2, **settings):
        config = Settings(
            _env_file=None,
            ews_email="user@example.test",
            ews_auth_type="basic",
            ews_username="user@example.test",
            ews_password="fake",
            ews_worker_pool_size=workers,
            ews_tool_deadline_seconds=deadline,
            **settings,
        )
        client = EWSClient(config, Mock())
        client.get_account = Mock()
        return tool_class(client)

    return make


class FakeExchangeTool(BaseTool):
    def get_schema(self):
        return {"name": "fake_exchange"}

    async def execute(self, **kwargs):
        item = self.get_account().fetch(**kwargs)
        return {"success": True, "item": item}


async def wait_for_worker(started):
    async with asyncio.timeout(1):
        while not started.is_set():
            await asyncio.sleep(0.001)


def test_shutdown_and_process_exit_with_blocked_exchange_worker():
    subprocess.run(
        [sys.executable, "-c", dedent("""
            import asyncio
            from threading import Event

            from src.ews_workers import ExchangeWorkers

            started = Event()
            release = Event()

            def blocked():
                started.set()
                release.wait()

            async def main():
                workers = ExchangeWorkers(size=1, queue_depth=0)
                task = asyncio.create_task(workers.run(blocked))
                async with asyncio.timeout(2):
                    while not started.is_set():
                        await asyncio.sleep(0.001)
                    await workers.shutdown()
                assert not task.done()

            asyncio.run(main())
        """)],
        check=True,
        timeout=10,
    )


@pytest.mark.parametrize("message, expected", [
    (
        """Rejected sender@example.test: {'subject': "Private \\"meeting\\"", """
        """'display_name': 'Example Person', 'body': 'Private text'}""",
        """Rejected [redacted]: {'subject': [redacted], """
        """'display_name': [redacted], 'body': [redacted]}""",
    ),
    ("Bad Body: first line\nsecond line, including punctuation", "Bad Body: [redacted]"),
    ("Invalid <t:DisplayName>Example Person</t:DisplayName> in item", "Invalid [redacted] in item"),
    ("Access denied for \"a b\"@example.test", "Access denied for [redacted]"),
    (
        "Mailbox(name='Example Person', email_address='sender@example.test')",
        "Mailbox(name=[redacted], email_address=[redacted])",
    ),
    ("From Example Person <sender@example.test>", "[redacted]"),
    ("Rejected: Example Person <sender@example.test>", "Rejected: [redacted]"),
    ('Rejected: "Example: Person" <sender@example.test>', "Rejected: [redacted]"),
    ("sender=Example Person", "sender=[redacted]"),
    ("email_subject=Private meeting", "email_subject=[redacted]"),
    ("from='Example Sender', to='Example Recipient'", "from=[redacted], to=[redacted]"),
    ("sender_display_name=Example Person", "sender_display_name=[redacted]"),
])
def test_redact_error_message(message, expected):
    assert redact_error_message(message) == expected


@pytest.fixture
def configured_logs(monkeypatch, tmp_path):
    monkeypatch.setattr(logging_config, "resolve_log_dir", lambda: tmp_path)
    root = logging.getLogger()
    handlers = root.handlers[:]
    filters = [handler.filters[:] for handler in handlers]
    loggers = [root, *(logging.getLogger(name) for name in (
        "exchangelib", "urllib3", "requests", "requests_ntlm",
    ))]
    levels = [logger.level for logger in loggers]
    with StringIO() as stderr:
        try:
            with redirect_stderr(stderr):
                logging_config.setup_logging("DEBUG")
            yield tmp_path, stderr
        finally:
            for handler in root.handlers[:]:
                if handler not in handlers:
                    root.removeHandler(handler)
                    handler.close()
            for handler, original_filters in zip(handlers, filters):
                handler.filters[:] = original_filters
            for logger, level in zip(loggers, levels):
                logger.setLevel(level)


@pytest.mark.parametrize("logger_name", ["src.services.email_service", "src.adapters.gal_adapter"])
def test_service_logs_redact_debug_and_tracebacks(configured_logs, logger_name):
    log_dir, stderr = configured_logs
    logger = logging.getLogger(logger_name)
    private_subject = "email_subject=Private meeting"
    private_sender = "Mailbox(name='Example Person', email_address='sender@example.test')"
    logger.debug("Debug diagnostic: %s", private_subject)
    try:
        raise RuntimeError(private_subject)
    except RuntimeError as error:
        try:
            raise ValueError(private_sender) from error
        except ValueError:
            logger.exception("Error diagnostic: %s", private_sender)

    main_log = (log_dir / "ews-mcp.log").read_text()
    error_log = (log_dir / "ews-mcp-errors.log").read_text()
    assert "Debug diagnostic: email_subject=[redacted]" in main_log
    for output in (main_log, error_log, stderr.getvalue()):
        assert "Error diagnostic: Mailbox(name=[redacted], email_address=[redacted])" in output
        assert "Traceback (most recent call last):" in output
        assert "RuntimeError: email_subject=[redacted]" in output
        assert "ValueError: Mailbox(name=[redacted], email_address=[redacted])" in output
        assert "Private meeting" not in output
        assert "Example Person" not in output
        assert "sender@example.test" not in output


@pytest.mark.asyncio
async def test_failed_tool_logs_redacted_error(make_tool, caplog, configured_logs):
    tool = make_tool(FakeExchangeTool)

    def fetch():
        try:
            raise ToolExecutionError("Rejected sender@example.test: subject=Private meeting")
        except ToolExecutionError as error:
            tool.logger.exception("Fetch failed: %s", error)
            raise

    tool.ews_client.get_account.return_value.fetch.side_effect = fetch
    try:
        result = await tool.safe_execute()
        assert result["success"] is False
        metrics = tool.log_manager.log_activity.call_args.kwargs["result"]
        assert metrics["error_type"] == "ToolExecutionError"
        assert metrics["error_message"] == "Rejected [redacted]: subject=[redacted]"
        assert caplog.records[-1].getMessage() == "Fetch failed: Rejected [redacted]: subject=[redacted]"
        assert "ToolExecutionError: Rejected [redacted]: subject=[redacted]" in caplog.text
        assert "sender@example.test" not in caplog.text
        assert "Private meeting" not in caplog.text
    finally:
        await tool.ews_client.workers.shutdown()


def test_second_tool_completes_while_exchange_is_blocked(make_tool):
    tool = make_tool(FakeExchangeTool)
    started = Event()
    release = Event()

    def fetch(*, subject):
        if subject == "slow":
            started.set()
            assert release.wait(3)
        return subject

    tool.ews_client.get_account.return_value.fetch = Mock(side_effect=fetch)

    async def check():
        slow = asyncio.create_task(tool.safe_execute(subject="slow"))
        try:
            await wait_for_worker(started)
            fast = await asyncio.wait_for(tool.safe_execute(subject="fast"), timeout=1)
            assert fast == {"success": True, "item": "fast"}
            assert not slow.done()
        finally:
            release.set()
            await slow
            await tool.ews_client.workers.shutdown()

        entries = [call.kwargs for call in tool.log_manager.log_activity.call_args_list]
        assert len({entry["context"]["request_id"] for entry in entries}) == 2
        for entry in entries:
            assert entry["context"]["tool"] == "fake_exchange"
            assert entry["data"] == {}
            assert entry["result"]["started_at"]
            assert entry["result"]["duration_ms"] >= 0
            assert entry["result"]["status"] == "success"
            assert entry["result"]["response_bytes"] > 0
            assert "slow" not in str(entry) and "fast" not in str(entry)

    asyncio.run(check())


def test_deadline_counts_queue_time_and_retains_timed_out_worker(make_tool):
    tool = make_tool(FakeExchangeTool, workers=1, deadline=0.2)
    started = Event()
    release = Event()

    def fetch(*, subject):
        if subject == "slow":
            started.set()
            assert release.wait(3)
        return subject

    account = tool.ews_client.get_account.return_value
    account.fetch = Mock(side_effect=fetch)

    async def check():
        slow = asyncio.create_task(tool.safe_execute(subject="slow"))
        try:
            await wait_for_worker(started)
            result = await slow
            assert result["error_type"] == "ToolTimeoutError"
            assert result["error"] == "ToolTimeoutError: Tool deadline exceeded."
            assert not release.is_set()

            for _ in range(3):
                queued = await tool.safe_execute(subject="queued")
                assert queued["error_type"] == "ToolTimeoutError"
            account.fetch.assert_called_once_with(subject="slow")
        finally:
            release.set()
            await slow

        try:
            fast = await tool.safe_execute(subject="fast")
            assert fast["success"]
            assert account.fetch.call_count == 2
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


def test_full_worker_queue_rejects_immediately(make_tool):
    tool = make_tool(FakeExchangeTool, workers=1, ews_worker_queue_depth=1)
    started = Event()
    release = Event()

    def fetch(*, subject):
        if subject == "slow":
            started.set()
            assert release.wait(3)
        return subject

    tool.ews_client.get_account.return_value.fetch = Mock(side_effect=fetch)

    async def check():
        slow = asyncio.create_task(tool.safe_execute(subject="slow"))
        queued = None
        try:
            await wait_for_worker(started)
            queued = asyncio.create_task(tool.safe_execute(subject="queued"))
            await asyncio.sleep(0)
            busy = await asyncio.wait_for(tool.safe_execute(subject="busy"), 0.5)
            assert busy["error_type"] == "ExchangeBusyError"
            assert "Retry" in busy["error"]
            assert not queued.done()
        finally:
            release.set()
            await slow
            if queued is not None:
                assert (await queued)["item"] == "queued"
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


@pytest.mark.asyncio
async def test_cancelled_queued_tool_frees_queue_slot(make_tool):
    tool = make_tool(FakeExchangeTool, workers=1, ews_worker_queue_depth=1)
    workers = tool.ews_client.workers
    started = Event()
    release = Event()

    def fetch(*, subject):
        if subject == "running":
            started.set()
            assert release.wait(3)
        return subject

    account = tool.ews_client.get_account.return_value
    account.fetch = Mock(side_effect=fetch)
    running = asyncio.create_task(tool.safe_execute(subject="running"))
    replacement = None
    try:
        await wait_for_worker(started)
        queued = asyncio.create_task(tool.safe_execute(subject="cancelled"))
        await asyncio.sleep(0)
        assert workers._waiting == 1
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert workers._waiting == 0

        replacement = asyncio.create_task(tool.safe_execute(subject="replacement"))
        await asyncio.sleep(0)
        assert workers._waiting == 1
        account.fetch.assert_called_once_with(subject="running")
    finally:
        release.set()
        await running
        if replacement is not None:
            assert (await replacement)["item"] == "replacement"
        await workers.shutdown()

    assert workers._waiting == 0
    assert account.fetch.call_count == 2


def test_registered_exchange_mutations_are_classified(make_tool):
    client = make_tool(FakeExchangeTool).ews_client
    settings = SimpleNamespace(**dict.fromkeys((
        "enable_email", "enable_calendar", "enable_contacts", "enable_tasks",
        "enable_ai", "enable_semantic_search", "enable_agent",
    ), True))
    server = SimpleNamespace(settings=settings, ews_client=client, logger=Mock(), tools={}, server=None)
    EWSMCPServer.register_tools(server)

    mutating = {
        "create_draft", "update_draft", "create_reply_draft", "create_forward_draft",
        "send_email", "delete_email", "move_email", "update_email", "copy_email",
        "reply_email", "forward_email", "add_attachment", "delete_attachment",
        "attach_email_to_draft", "create_appointment", "update_appointment",
        "delete_appointment", "respond_to_meeting", "create_contact", "update_contact",
        "delete_contact", "create_task", "update_task", "complete_task", "delete_task",
        "manage_folder", "execute_approved_action", "evaluate_rules_on_message", "apply_oof_policy",
    }
    assert {name for name, tool in server.tools.items() if tool.is_mutating({})} == mutating
    assert server.tools["oof_settings"].is_mutating({"action": "set"})
    assert not server.tools["oof_settings"].is_mutating({"action": "get"})
    for name in ("send_email", "evaluate_rules_on_message", "apply_oof_policy"):
        assert not server.tools[name].is_mutating({"dry_run": True})


def test_send_past_deadline_reports_unknown_outcome(make_tool, monkeypatch):
    tool = make_tool(SendEmailTool, workers=1, deadline=0.2)
    started = Event()
    release = Event()
    completed = Event()

    async def send(**kwargs):
        started.set()
        assert release.wait(3)
        completed.set()
        return {"success": True}

    monkeypatch.setattr(tool, "execute", send)

    async def check():
        sending = asyncio.create_task(tool.safe_execute())
        try:
            await wait_for_worker(started)
            result = await sending
            assert result["error_type"] == "ToolOutcomeUnknownError"
            assert "Check mailbox state before retrying" in result["error"]
            assert not completed.is_set()
            await asyncio.wait_for(tool.ews_client.workers.shutdown(), 0.5)
        finally:
            release.set()
            await sending
            await wait_for_worker(completed)

    asyncio.run(check())


def calendar_item(item_id, day=1):
    start = datetime(2025, 1, day, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=item_id, start=start, end=start + timedelta(hours=1), type="Single",
        uid=None, original_start=None, _start_timezone=None,
    )


@pytest.mark.parametrize("maximum, expected, windows", [
    (1, ["A"], 1),
    (3, ["A", "B", "C"], 2),
])
def test_calendar_caps_results_and_deduplicates_windows(make_tool, maximum, expected, windows):
    tool = make_tool(GetCalendarTool, ews_calendar_window_days=2)
    calendar = tool.ews_client.get_account.return_value.calendar
    batches = [
        [calendar_item("A"), calendar_item("B")],
        [calendar_item("B"), calendar_item("C", day=4), calendar_item("D", day=4),
         calendar_item("E", day=5)],
    ]
    views = [Mock() for _ in batches]
    for view, batch in zip(views, batches):
        # The fake ignores max_items to exercise the local lookahead as well.
        view.only.return_value.order_by.return_value = iter(batch)
    calendar.view.side_effect = views

    async def check():
        try:
            result = await tool.safe_execute(
                start_date="2025-01-01T00:00:00Z",
                end_date="2025-01-07T00:00:00Z",
                max_results=maximum,
            )
        finally:
            await tool.ews_client.workers.shutdown()

        assert [item["item_id"] for item in result["events"]] == expected
        assert result["truncated"] is True
        if windows == 1:
            assert "covered_until" not in result
            assert "next_start" not in result
            assert "Narrow the date range" in result["message"]
        else:
            assert result["covered_until"] == "2025-01-03T00:00:00+00:00"
            assert result["next_start"] == "2025-01-04T00:00:00+00:00"
        calls = [call.kwargs for call in calendar.view.call_args_list]
        assert len(calls) == windows
        for call in calls:
            assert call["end"] - call["start"] == timedelta(days=2)
            assert call["max_items"] == maximum + 1
        if windows == 2:
            assert calls[0]["end"] == calls[1]["start"]

    asyncio.run(check())


def test_calendar_clamps_items_and_truncates_at_window_cap(make_tool):
    tool = make_tool(GetCalendarTool, ews_calendar_window_days=1, ews_calendar_max_windows=1)
    calendar = tool.ews_client.get_account.return_value.calendar
    calendar.view.return_value.only.return_value.order_by.return_value = iter([calendar_item("A")])

    async def check():
        try:
            result = await tool.safe_execute(start_date="2025-01-01", days_ahead=3, max_results=9000)
            assert result["truncated"] is True
            assert result["covered_until"] == calendar.view.call_args.kwargs["end"].isoformat()
            assert [event["item_id"] for event in result["events"]] == ["A"]
            calendar.view.assert_called_once()
            assert calendar.view.call_args.kwargs["max_items"] == 1001
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


def test_calendar_deadline_returns_collected_events(make_tool):
    tool = make_tool(GetCalendarTool, deadline=0.2, ews_calendar_window_days=1)
    calendar = tool.ews_client.get_account.return_value.calendar
    paging = Event()
    release = Event()

    def view(**kwargs):
        if calendar.view.call_count == 2:
            paging.set()
            assert release.wait(3)
        batch = Mock()
        batch.only.return_value.order_by.return_value = iter([calendar_item("A")])
        return batch

    calendar.view.side_effect = view

    async def check():
        reading = asyncio.create_task(tool.safe_execute(start_date="2025-01-01", days_ahead=3))
        try:
            await wait_for_worker(paging)
            result = await reading
            assert result["truncated"] is True
            assert result["covered_until"] == calendar.view.call_args_list[0].kwargs["end"].isoformat()
            assert "next_start" not in result
            assert "Narrow the date range" in result["message"]
            assert [event["item_id"] for event in result["events"]] == ["A"]
        finally:
            release.set()
            await reading
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_at_limit", [False, True])
async def test_first_calendar_window_can_continue_from_last_returned_event(make_tool, cut_at_limit):
    tool = make_tool(GetCalendarTool)
    calendar = tool.ews_client.get_account.return_value.calendar
    next_row = calendar_item("B", day=3) if cut_at_limit else ToolTimeoutError()
    calendar.view.return_value.only.return_value.order_by.return_value = iter([
        calendar_item("A", day=2), next_row,
    ])
    try:
        result = await tool.safe_execute(start_date="2025-01-01", max_results=1)
        assert result["truncated"] is True
        assert [event["item_id"] for event in result["events"]] == ["A"]
        assert "covered_until" not in result
        assert result["next_start"] == "2025-01-02T00:00:00+00:00"
    finally:
        await tool.ews_client.workers.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("maximum", [-1, True, 1.5, "2", None])
async def test_calendar_rejects_invalid_max_results_before_account_lookup(make_tool, maximum):
    tool = make_tool(GetCalendarTool)
    try:
        result = await tool.safe_execute(max_results=maximum)
        assert result["error_type"] == "ValidationError"
        assert "max_results" in result["error"]
        tool.ews_client.get_account.assert_not_called()
    finally:
        await tool.ews_client.workers.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("maximum", [0, 1])
async def test_calendar_exact_limit_is_complete(make_tool, maximum):
    tool = make_tool(GetCalendarTool, ews_calendar_window_days=1)
    calendar = tool.ews_client.get_account.return_value.calendar
    first = [calendar_item("A")] if maximum else []
    views = [Mock(), Mock()]
    for view in views:
        # The second window contains only the already returned occurrence.
        view.only.return_value.order_by.return_value = iter(first)
    calendar.view.side_effect = views

    try:
        result = await tool.safe_execute(start_date="2025-01-01", days_ahead=2, max_results=maximum)
        assert result["success"]
        assert len(result["events"]) == maximum
        assert result["truncated"] is False
        assert "covered_until" not in result
        assert calendar.view.call_count == 2
    finally:
        await tool.ews_client.workers.shutdown()


class FakeQuery:
    def __init__(self, items):
        self.items = items
        self.count = Mock(return_value=len(items))

    def filter(self, *args, **kwargs):
        return self

    def only(self, *args):
        return self

    def order_by(self, *args):
        return self

    def __getitem__(self, page):
        return iter(self.items[page])


@pytest.mark.asyncio
async def test_contact_analysis_gather_reuses_current_worker(make_tool):
    tool = make_tool(AnalyzeContactsTool, workers=1, ews_worker_queue_depth=0)
    # Exercise the real gather calls when entered from a worker-owned tool.
    tool.run_on_worker = True
    account = tool.ews_client.get_account.return_value
    account.default_timezone = timezone.utc
    person = SimpleNamespace(email_address="contact@example.test", name="Contact")
    now = datetime.now(timezone.utc)
    caller = get_ident()
    threads = []

    def query_for(item):
        def query(**kwargs):
            threads.append(get_ident())
            return FakeQuery([item])
        return query

    account.inbox.filter.side_effect = query_for(SimpleNamespace(sender=person, datetime_received=now))
    account.sent.filter.side_effect = query_for(SimpleNamespace(to_recipients=[person], datetime_sent=now))
    try:
        result = await tool.safe_execute(analysis_type="top_contacts")
        assert result["success"]
        assert result["top_contacts"][0]["total_emails"] == 2
        assert len(threads) == 2
        assert threads[0] == threads[1] != caller
    finally:
        await tool.ews_client.workers.shutdown()


@pytest.mark.parametrize("mode", ["quick", "advanced", "full_text"])
def test_search_only_counts_when_requested(make_tool, mode):
    tool = make_tool(SearchEmailsTool)
    inbox = tool.ews_client.get_account.return_value.inbox
    inbox.name = "Inbox"
    query = FakeQuery([SimpleNamespace(id="A"), SimpleNamespace(id="B")])
    inbox.all.return_value = query
    inbox.filter.return_value = query

    async def check():
        args = dict(mode=mode, query="example", start_date="2025-01-01",
                    search_scope=["inbox"], fields=["message_id"], max_results=1)
        try:
            page = await tool.safe_execute(**args)
            assert page["count"] == 1
            assert page["total_available"] is None
            assert page["has_more"] is True
            assert page["next_offset"] == 1
            final_page = await tool.safe_execute(**args, offset=page["next_offset"], include_total="false")
            assert final_page["count"] == 1
            assert page["items"] == [{"message_id": "A"}]
            assert final_page["items"] == [{"message_id": "B"}]
            assert final_page["has_more"] is False
            assert "next_offset" not in final_page
            query.count.assert_not_called()
            exact = await tool.safe_execute(**args, include_total=True)
            assert exact["total_available"] == 2
            assert exact["next_offset"] == 1
            query.count.assert_called_once_with()
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["quick", "advanced", "full_text"])
def test_search_deadline_during_paging_returns_collected_items(make_tool, mode):
    tool = make_tool(SearchEmailsTool, deadline=0.2)
    inbox = tool.ews_client.get_account.return_value.inbox
    inbox.name = "Inbox"
    paging = Event()
    release = Event()

    class SlowQuery(FakeQuery):
        def __getitem__(self, page):
            if page.start:
                paging.set()
                assert release.wait(3)
            return super().__getitem__(page)

    query = SlowQuery([SimpleNamespace(id=str(i)) for i in range(60)])
    inbox.all.return_value = query
    inbox.filter.return_value = query

    async def check():
        searching = asyncio.create_task(tool.safe_execute(
            mode=mode, subject_contains="example", query="example",
            search_scope=["inbox"], fields=["id"], max_results=60,
        ))
        try:
            await wait_for_worker(paging)
            result = await searching
            assert result["success"]
            assert result["truncated"] is True
            assert result["count"] == 50
            assert result["has_more"] is True
            assert result["next_offset"] == 50
            assert "Narrow the date range" in result["message"]
            query.count.assert_not_called()
        finally:
            release.set()
            await searching
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


@pytest.mark.asyncio
async def test_search_deadline_in_later_folder_omits_next_offset(make_tool):
    tool = make_tool(SearchEmailsTool, deadline=0.2)
    account = tool.ews_client.get_account.return_value
    account.inbox.filter.return_value = FakeQuery([SimpleNamespace(id="A")])
    paging = Event()
    release = Event()

    def slow_filter(*args):
        paging.set()
        assert release.wait(3)
        return FakeQuery([SimpleNamespace(id="B")])

    account.sent.filter.side_effect = slow_filter
    searching = asyncio.create_task(tool.safe_execute(
        mode="advanced", subject_contains="example", search_scope=["inbox", "sent"],
        fields=["message_id"],
    ))
    try:
        await wait_for_worker(paging)
        result = await searching
        assert result["items"] == [{"message_id": "A"}]
        assert result["truncated"] is True
        assert result["has_more"] is True
        assert "next_offset" not in result
        assert "order and offsets are unreliable" in result["message"]
    finally:
        release.set()
        await searching
        await tool.ews_client.workers.shutdown()


@pytest.mark.asyncio
async def test_single_folder_exact_phrase_offset_skips_only_matches(make_tool):
    tool = make_tool(SearchEmailsTool)
    inbox = tool.ews_client.get_account.return_value.inbox
    inbox.filter.return_value = FakeQuery([
        SimpleNamespace(id="unmatched-1", subject="other"),
        SimpleNamespace(id="A", subject="MATCH THIS"),
        SimpleNamespace(id="unmatched-2", subject="other"),
        SimpleNamespace(id="B", subject="match this"),
    ])
    args = dict(mode="full_text", query="match this", search_scope=["inbox"],
                search_in=["subject"], exact_phrase=True, max_results=1, fields=["message_id"])
    try:
        first = await tool.safe_execute(**args)
        assert first["items"] == [{"message_id": "A"}]
        assert first["next_offset"] == 1
        last = await tool.safe_execute(**args, offset=first["next_offset"])
        assert last["items"] == [{"message_id": "B"}]
        assert last["has_more"] is False
    finally:
        await tool.ews_client.workers.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [50, 501])
async def test_exact_phrase_deadline_only_returns_advancing_offset(make_tool, matches):
    tool = make_tool(SearchEmailsTool)
    inbox = tool.ews_client.get_account.return_value.inbox

    class TimedOutQuery(FakeQuery):
        def __getitem__(self, page):
            if page.start >= matches:
                raise ToolTimeoutError()
            return super().__getitem__(page)

    # Fill whole raw batches, including unmatched rows in the final batch.
    items = [SimpleNamespace(id=str(i), subject="match this") for i in range(matches)]
    items += [SimpleNamespace(id="other", subject="unmatched")] * (-matches % 50)
    inbox.filter.return_value = TimedOutQuery(items)
    try:
        result = await tool.safe_execute(
            mode="full_text", query="match this", search_scope=["inbox"],
            search_in=["subject"], exact_phrase=True, offset=500, max_results=50,
            fields=["message_id"],
        )
        assert result["has_more"] is True
        assert result["truncated"] is True
        if matches == 50:
            assert result["items"] == []
            assert "next_offset" not in result
            assert "Narrow the date range" in result["message"]
        else:
            assert result["items"] == [{"message_id": "500"}]
            assert result["next_offset"] == 501
    finally:
        await tool.ews_client.workers.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("name,value", [
    ("max_results", -1), ("max_results", 1001), ("max_results", 1.5),
    ("offset", -1), ("offset", 10_001), ("offset", "wrong"), ("offset", True),
])
async def test_search_rejects_invalid_paging_before_account_lookup(make_tool, name, value):
    tool = make_tool(SearchEmailsTool)
    try:
        result = await tool.safe_execute(**{name: value})
        assert result["error_type"] == "ValidationError"
        assert name in result["error"]
        tool.ews_client.get_account.assert_not_called()
    finally:
        await tool.ews_client.workers.shutdown()


@pytest.mark.parametrize("mode", ["advanced", "full_text"])
@pytest.mark.parametrize("during_lookup", [False, True])
def test_search_access_denied_is_local_to_one_folder(make_tool, mode, during_lookup):
    tool = make_tool(SearchEmailsTool)
    account = tool.ews_client.get_account.return_value
    account.inbox.name = "Inbox"
    account.sent.name = "Sent"
    account.inbox.filter.return_value = FakeQuery([SimpleNamespace(id="A"), SimpleNamespace(id="B")])

    class DeniedQuery(FakeQuery):
        def __getitem__(self, page):
            raise ErrorAccessDenied("Folder access denied")

    if during_lookup:
        type(account).sent = PropertyMock(side_effect=ErrorAccessDenied("Folder access denied"))
    else:
        account.sent.filter.return_value = DeniedQuery([])

    async def check():
        try:
            result = await tool.safe_execute(
                mode=mode, subject_contains="example", query="example",
                search_scope=["inbox", "sent"], fields=["id"], max_results=1,
            )
            assert result["success"]
            assert result["truncated"]
            assert result["count"] == 1
            assert result["has_more"] is True
            assert "next_offset" not in result
            assert "order and offsets are unreliable" in result["message"]
            errors = result["meta"]["per_folder_errors"]
            assert [(error["folder"].lower(), error["error_code"]) for error in errors] == [
                ("sent", "ACCESS_DENIED")
            ]
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["advanced", "full_text"])
def test_multi_folder_offsets_follow_combined_sort_order(make_tool, mode):
    tool = make_tool(SearchEmailsTool)
    account = tool.ews_client.get_account.return_value
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    account.inbox.filter.return_value = FakeQuery([
        SimpleNamespace(id="C", datetime_received=start + timedelta(days=2)),
        SimpleNamespace(id="A", datetime_received=start),
    ])
    account.sent.filter.return_value = FakeQuery([
        SimpleNamespace(id="B", datetime_received=start + timedelta(days=1)),
    ])

    async def check():
        try:
            args = dict(mode=mode, subject_contains="example", query="example",
                        search_scope=["inbox", "sent"], fields=["message_id"], max_results=2)
            first = await tool.safe_execute(**args)
            assert [item["message_id"] for item in first["items"]] == ["C", "B"]
            second = await tool.safe_execute(**args, offset=first["next_offset"])
            assert [item["message_id"] for item in second["items"]] == ["A"]
            assert not second["has_more"]
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


@pytest.mark.asyncio
async def test_multi_folder_subject_order_is_case_insensitive(make_tool):
    tool = make_tool(SearchEmailsTool)
    account = tool.ews_client.get_account.return_value
    account.inbox.filter.return_value = FakeQuery([
        SimpleNamespace(id="A", subject="apple"),
        SimpleNamespace(id="C", subject="Cherry"),
    ])
    account.sent.filter.return_value = FakeQuery([SimpleNamespace(id="B", subject="Banana")])
    try:
        result = await tool.safe_execute(
            mode="advanced", subject_contains="example", search_scope=["inbox", "sent"],
            sort_by="subject", sort_order="ascending", fields=["message_id"], max_results=2,
        )
        assert result["items"] == [{"message_id": "A"}, {"message_id": "B"}]
        assert result["has_more"] is True
    finally:
        await tool.ews_client.workers.shutdown()


def test_rest_serializes_once_and_non_raising_result_resets_breaker(make_tool, monkeypatch):
    tool = make_tool(FakeExchangeTool)
    breaker = Mock()
    monkeypatch.setattr(base, "get_circuit_breaker", lambda: breaker)
    from src import openapi_adapter

    dumps = Mock(wraps=openapi_adapter.safe_json_dumps)
    monkeypatch.setattr(openapi_adapter, "safe_json_dumps", dumps)

    async def execute(**kwargs):
        return {"success": False, "error": "No result"}

    monkeypatch.setattr(tool, "execute", execute)
    adapter = OpenAPIAdapter(None, {"fake_exchange": tool})

    async def check():
        try:
            status, payload = await adapter.handle_rest_request("fake_exchange", b"{}", serialized=True)
            assert status == 500
            assert payload == (
                b'{"success": false, "data": {"success": false, "error": "No result"}, "message": "No result"}'
            )
            dumps.assert_called_once()
            breaker.record_success.assert_called_once()
            breaker.record_failure.assert_not_called()
            metrics = tool.log_manager.log_activity.call_args.kwargs["result"]
            assert metrics["response_bytes"] == len(payload)
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


@pytest.mark.parametrize("error, error_type, retry_after", [
    (ErrorServerBusy("busy", back_off=5), "ExchangeThrottledError", 5),
    (RateLimitError("back off", wait=12), "ExchangeThrottledError", 12),
    (UnauthorizedError("expired"), "AuthenticationError", None),
])
def test_search_surfaces_typed_exchange_failure(make_tool, error, error_type, retry_after):
    tool = make_tool(SearchEmailsTool)
    inbox = tool.ews_client.get_account.return_value.inbox
    inbox.name = "Inbox"

    class FailingQuery(FakeQuery):
        def __getitem__(self, page):
            raise error

    inbox.all.return_value = FailingQuery([])

    async def check():
        try:
            result = await tool.safe_execute(subject_contains="example")
            assert not result["success"]
            assert result["error_type"] == error_type
            assert result.get("retry_after_seconds") == retry_after
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())


def test_retry_policy_reports_backoff_that_exceeds_remaining_tool_budget():
    policy = DeadlineAwareRetryPolicy(max_wait=30)
    token = tool_deadline.set(monotonic() + 2)
    try:
        with pytest.raises(ExchangeThrottledError) as failure:
            policy.back_off(5)
        assert failure.value.retry_after_seconds == 5
        assert policy.back_off_until is not None
    finally:
        tool_deadline.reset(token)


def test_delegated_tool_reuses_the_worker_at_capacity(make_tool):
    class DelegatingTool(FakeExchangeTool):
        async def execute(self, **kwargs):
            return await FakeExchangeTool(self.ews_client).safe_execute(**kwargs)

    tool = make_tool(DelegatingTool, workers=1, deadline=1)
    tool.ews_client.get_account.return_value.fetch.return_value = "delegated"

    async def check():
        try:
            assert await tool.safe_execute() == {"success": True, "item": "delegated"}
        finally:
            await tool.ews_client.workers.shutdown()

    asyncio.run(check())
