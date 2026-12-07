"""Tests for core.profile: reading a profile, which schedules a room follows, names, and the night temperature rule (D78)."""

from custom_components.hearth.core.profile import (
    NAME_DUPLICATE,
    NAME_EMPTY,
    NAME_RESERVED,
    NORMAL,
    Profile,
    active_schedule_ids,
    handback_ids,
    known_schedule_ids,
    plan_night,
    profile_by_id,
    profile_by_option,
    profile_from_data,
    profile_issue_key,
    profile_only_ids,
    profile_options,
    validate_name,
)

GUESTS = Profile("sub1", "Guests", ("switch.schedule_office_guests",), 18.0, False, False)
SICK = Profile("sub2", "Sick day", ("switch.schedule_office_sick", "switch.schedule_office_weekday"), None, True, True)
NORMAL_IDS = ["switch.schedule_office_weekday", "switch.schedule_office_weekend"]


# ---------------------------------------------------------------- reading a profile


def test_profile_from_data_reads_every_field() -> None:
    data = {
        "name": " Guests ",
        "schedules": ["switch.a", "switch.a", "switch.b"],
        "night_temperature": 18,
        "learn_from_manual_changes": True,
        "forecast_skip": True,
    }
    assert profile_from_data("id1", "Title", data) == Profile("id1", "Guests", ("switch.a", "switch.b"), 18.0, True, True)


def test_profile_from_data_defaults_are_off_and_empty() -> None:
    profile = profile_from_data("id1", "Guests", {"schedules": "switch.a"})
    assert profile == Profile("id1", "Guests", ("switch.a",), None, False, False)  # learning off, forecast skip off, no night temperature
    assert profile_from_data("id1", "Guests", {}).schedules == ()
    assert profile_from_data("id1", "Guests", {"night_temperature": ""}).night_temp is None
    assert profile_from_data("id1", "Guests", {"night_temperature": "warm"}).night_temp is None


# ---------------------------------------------------------------- the select


def test_options_are_normal_then_each_profile() -> None:
    assert profile_options([GUESTS, SICK]) == [NORMAL, "Guests", "Sick day"]
    assert profile_options([]) == [NORMAL]


def test_option_lookup_ignores_case_and_returns_none_for_normal_or_unknown() -> None:
    assert profile_by_option([GUESTS, SICK], "guests") is GUESTS
    assert profile_by_option([GUESTS, SICK], NORMAL) is None
    assert profile_by_option([GUESTS, SICK], "Holiday") is None
    assert profile_by_option([GUESTS], None) is None
    assert profile_by_id([GUESTS, SICK], "sub2") is SICK
    assert profile_by_id([GUESTS, SICK], "gone") is None
    assert profile_by_id([GUESTS], None) is None


def test_names_must_be_unique_not_empty_and_not_normal() -> None:
    assert validate_name("Holiday", ["Guests"]) is None
    assert validate_name("  ", []) == NAME_EMPTY
    assert validate_name("normal", []) == NAME_RESERVED
    assert validate_name(" guests", ["Guests"]) == NAME_DUPLICATE


# ---------------------------------------------------------------- which schedules the room follows


def test_a_profile_replaces_the_rooms_schedules_while_it_is_on() -> None:
    assert active_schedule_ids(NORMAL_IDS, None) == NORMAL_IDS
    assert active_schedule_ids(NORMAL_IDS, GUESTS) == ["switch.schedule_office_guests"]
    assert active_schedule_ids(NORMAL_IDS, SICK) == ["switch.schedule_office_sick", "switch.schedule_office_weekday"]


def test_the_known_schedules_are_the_rooms_and_every_profiles_without_repeats() -> None:
    assert known_schedule_ids(NORMAL_IDS, [GUESTS, SICK]) == [
        "switch.schedule_office_weekday",
        "switch.schedule_office_weekend",
        "switch.schedule_office_guests",
        "switch.schedule_office_sick",
    ]
    assert known_schedule_ids(NORMAL_IDS, []) == NORMAL_IDS
    assert known_schedule_ids([], [GUESTS]) == ["switch.schedule_office_guests"]


def test_profile_only_schedules_leave_out_the_rooms_own() -> None:
    assert profile_only_ids(NORMAL_IDS, [GUESTS, SICK]) == ["switch.schedule_office_guests", "switch.schedule_office_sick"]
    assert profile_only_ids([], [GUESTS]) == ["switch.schedule_office_guests"]


def test_room_repair_keys_have_profile_forms() -> None:
    assert profile_issue_key("scheduler_day_conflict") == "profile_day_conflict"
    assert profile_issue_key("scheduler_shared_source") == "profile_shared_source"
    assert profile_issue_key("scheduler_unsupported_action") == "profile_unsupported_action"
    assert profile_issue_key("scheduler_source_enabled") is None


# ---------------------------------------------------------------- the night temperature (D61 rule)


def test_activating_writes_the_night_temperature_and_records_what_was_there() -> None:
    plan = plan_night(18.0, None, 15.0)
    assert (plan.action, plan.value, plan.record) == ("write", 18.0, {"found": 15.0, "written": 18.0})


def test_nothing_to_do_without_a_night_temperature_or_a_record() -> None:
    assert plan_night(None, None, 15.0).action == "none" and plan_night(None, None, 15.0).record is None


def test_in_force_and_unchanged_is_left_alone() -> None:
    record = {"found": 15.0, "written": 18.0}
    plan = plan_night(18.0, record, 18.0)
    assert plan.action == "none" and plan.record == record


def test_leaving_restores_only_while_eco_still_holds_what_hearth_wrote() -> None:
    record = {"found": 15.0, "written": 18.0}
    restore = plan_night(None, record, 18.0)
    assert (restore.action, restore.value, restore.record) == ("restore", 15.0, None)
    left = plan_night(None, record, 17.0)  # someone changed it meanwhile: theirs stands
    assert (left.action, left.value, left.record) == ("leave", None, None)


def test_an_edit_made_while_the_profile_is_on_stands_until_it_ends() -> None:
    record = {"found": 15.0, "written": 18.0}
    plan = plan_night(18.0, record, 19.0)  # same wanted value, eco edited by someone: not clobbered
    assert plan.action == "none" and plan.record == record


def test_switching_straight_to_another_profile_keeps_the_original_value() -> None:
    record = {"found": 15.0, "written": 18.0}
    plan = plan_night(17.0, record, 18.0)
    assert (plan.action, plan.value, plan.record) == ("write", 17.0, {"found": 15.0, "written": 17.0})
    # ... unless eco was edited in between: that value is then the normal one
    edited = plan_night(17.0, record, 16.0)
    assert (edited.action, edited.record) == ("write", {"found": 16.0, "written": 17.0})


def test_already_at_the_wanted_value_records_it_but_writes_nothing_and_restores_nothing() -> None:
    plan = plan_night(18.0, None, 18.0)
    assert plan.action == "none" and plan.record == {"found": 18.0, "written": 18.0}
    assert plan_night(None, plan.record, 18.0).action == "none"


def test_an_unreadable_eco_number_waits_and_keeps_the_record() -> None:
    record = {"found": 15.0, "written": 18.0}
    plan = plan_night(None, record, None)
    assert plan.action == "wait" and plan.record == record
    assert plan_night(18.0, None, None).action == "wait"


# ---------------------------------------------------------------- hand-back (owner ruling 2026-12-07)

WEEKDAY, WEEKEND = NORMAL_IDS
GUEST = "switch.schedule_office_guests"


def test_with_normal_selected_the_hand_back_is_what_was_taken_as_it_always_was() -> None:
    assert handback_ids([WEEKDAY, WEEKEND], [WEEKDAY, WEEKEND, GUEST], None) == [WEEKDAY, WEEKEND]
    assert handback_ids([WEEKDAY, WEEKEND, GUEST], [WEEKDAY, WEEKEND, GUEST], None) == [WEEKDAY, WEEKEND, GUEST]  # a profile schedule found on


def test_with_a_profile_selected_its_schedules_go_back_and_the_normal_ones_stay_off() -> None:
    assert handback_ids([WEEKDAY, WEEKEND], [WEEKDAY, WEEKEND, GUEST], GUESTS) == [GUEST]


def test_a_selected_profile_schedule_goes_back_on_although_it_was_found_off() -> None:
    assert GUEST not in [WEEKDAY, WEEKEND]  # not in `taken`: Hearth found it off, as a profile's schedule normally is
    assert handback_ids([WEEKDAY, WEEKEND], [GUEST], GUESTS) == [GUEST]


def test_a_profile_schedule_hearth_never_switched_off_is_not_switched_on() -> None:
    both = Profile("sub3", "Both", (GUEST, "switch.schedule_shared_elsewhere"), None, False, False)
    assert handback_ids([WEEKDAY], [WEEKDAY, GUEST], both) == [GUEST]


def test_a_schedule_a_profile_shares_with_the_room_goes_back_once() -> None:
    mixed = Profile("sub4", "Mixed", (GUEST, WEEKDAY, GUEST), None, False, False)
    assert handback_ids([WEEKDAY, WEEKEND], [WEEKDAY, WEEKEND, GUEST], mixed) == [GUEST, WEEKDAY]
