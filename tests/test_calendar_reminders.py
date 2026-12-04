"""Offline coverage for appointment reminder inputs and saved fields."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from exchangelib import Account, CalendarItem
from exchangelib.folders import Calendar

from src.exceptions import ValidationError
from src.tools.calendar_tools import CreateAppointmentTool, UpdateAppointmentTool
from test_calendar_draft_fixes import VERSION, event, run, tool_instance


CREATE_ARGS = {
    "subject": "Appointment",
    "start_time": "2026-11-02T09:00:00Z",
    "end_time": "2026-11-02T10:00:00Z",
}


@pytest.mark.parametrize("reminder_args,enabled,minutes", [
    ({"reminder": False}, False, None),
    ({}, True, 15),
    ({"reminder_minutes": 0}, True, 0),
    ({"reminder": True}, True, 15),
    ({"reminder": True, "reminder_minutes": 5}, True, 5),
])
def test_create_reminder(monkeypatch, reminder_args, enabled, minutes):
    account = Mock(spec=Account, version=VERSION)
    account.calendar = Mock(spec=Calendar, account=account, id="calendar-id")
    saved = []

    def save(item):
        saved.append(item)
        item.id = "created-id"

    monkeypatch.setattr(CalendarItem, "save", save)
    run(tool_instance(CreateAppointmentTool, account), **CREATE_ARGS, **reminder_args)

    item, = saved
    assert item.reminder_is_set is enabled
    if minutes is not None:
        assert item.reminder_minutes_before_start == minutes


@pytest.mark.parametrize("kind,scope", [
    ("Single", "single"),
    ("Occurrence", "occurrence"),
    ("Exception", "occurrence"),
    ("RecurringMaster", "series"),
])
@pytest.mark.parametrize("reminder_args,enabled,minutes,changes_minutes", [
    ({"reminder": False}, False, 20, False),
    ({"reminder": True}, True, 20, False),
    ({"reminder_minutes": 0}, True, 0, True),
    ({"reminder": True, "reminder_minutes": 5}, True, 5, True),
])
def test_update_reminder(monkeypatch, kind, scope, reminder_args, enabled, minutes, changes_minutes):
    item = event(kind)
    item.reminder_is_set = not enabled
    item.reminder_minutes_before_start = 20
    account = SimpleNamespace(calendar=Mock(id="calendar-id", get=Mock(return_value=item)))
    save = Mock()
    monkeypatch.setattr(CalendarItem, "save", save)

    run(tool_instance(UpdateAppointmentTool, account), item_id=item.id, scope=scope, **reminder_args)

    assert item.reminder_is_set is enabled
    assert item.reminder_minutes_before_start == minutes
    expected_fields = ["reminder_is_set"]
    if changes_minutes:
        expected_fields.append("reminder_minutes_before_start")
    save.assert_called_once_with(update_fields=expected_fields)


@pytest.mark.parametrize("tool_class,args", [
    (CreateAppointmentTool, CREATE_ARGS),
    (UpdateAppointmentTool, {"item_id": "event-id"}),
])
@pytest.mark.parametrize("reminder_args,error", [
    ({"reminder": False, "reminder_minutes": 0}, "reminder_minutes cannot be supplied when reminder is false"),
    ({"reminder_minutes": -1}, "reminder_minutes.*greater than or equal to 0"),
])
def test_invalid_reminder_before_exchange(tool_class, args, reminder_args, error):
    tool = tool_instance(tool_class, Mock())
    with pytest.raises(ValidationError, match=error):
        run(tool, **args, **reminder_args)
    tool.get_account.assert_not_called()


@pytest.mark.parametrize("tool_class", [CreateAppointmentTool, UpdateAppointmentTool])
def test_reminder_schema(tool_class):
    schema = tool_instance(tool_class, Mock()).get_schema()["inputSchema"]
    reminder = schema["properties"]["reminder"]
    minutes = schema["properties"]["reminder_minutes"]
    assert reminder["type"] == "boolean"
    assert "no reminder" in reminder["description"]
    assert minutes["type"] == "integer"
    assert minutes["minimum"] == 0
    assert "0 means at time of event" in minutes["description"]
    assert not {"reminder", "reminder_minutes"}.intersection(schema["required"])
    if tool_class is CreateAppointmentTool:
        assert minutes["default"] == 15
    else:
        assert "default" not in minutes


def test_update_accepts_explicit_null_reminder_fields():
    from src.models import UpdateAppointmentRequest
    request = UpdateAppointmentRequest(reminder=None, reminder_minutes=None)
    assert request.reminder is None and request.reminder_minutes is None
