"""Tests for the timing state machine (no I/O involved)."""

from timing import EventKind, SystemState, TimingCore, TimingRecord

S = 1_000_000_000  # one second in ns
T0 = 1_700_000_000 * S


def kinds(events):
    return [e.kind for e in events]


def armed_core(**kwargs) -> TimingCore:
    core = TimingCore(**kwargs)
    core.arm()
    return core


def run_stone(core, tee_hog_s=3.0, hog_hog_s=None, start=T0):
    core.arm()
    core.handle_trigger('tee', start)
    core.handle_trigger('hog_close', start + int(tee_hog_s * S))
    if hog_hog_s is not None:
        core.handle_trigger('hog_far', start + int((tee_hog_s + hog_hog_s) * S))


def test_starts_idle_and_ignores_triggers():
    core = TimingCore()
    assert core.state == SystemState.IDLE
    assert core.handle_trigger('tee', T0) == []
    assert core.state == SystemState.IDLE


def test_arm_and_disarm():
    core = TimingCore()
    assert kinds(core.arm()) == [EventKind.ARMED]
    assert core.state == SystemState.ARMED
    assert core.arm() == []  # already armed
    assert kinds(core.disarm()) == [EventKind.DISARMED]
    assert core.state == SystemState.IDLE


def test_full_run():
    core = armed_core()

    events = core.handle_trigger('tee', T0)
    assert kinds(events) == [EventKind.MEASURING_STARTED]
    assert events[0].direction == 'forward'
    assert core.state == SystemState.MEASURING

    events = core.handle_trigger('hog_close', T0 + 3 * S)
    assert kinds(events) == [EventKind.TEE_HOG]
    assert events[0].value == 3000.0
    assert core.state == SystemState.COMPLETED
    assert len(core.history) == 1
    assert core.history[0].hog_to_hog_ms is None

    events = core.handle_trigger('hog_far', T0 + 13 * S)
    assert kinds(events) == [EventKind.HOG_HOG]
    assert events[0].value == 10000.0
    assert events[0].final is True
    assert core.state == SystemState.COMPLETED
    record = core.history[0]
    assert record.direction == 'forward'
    assert record.tee_to_hog_close_ms == 3000.0
    assert record.hog_to_hog_ms == 10000.0
    assert record.total_ms == 13000.0


def test_duplicate_triggers_are_dropped():
    core = armed_core()
    assert core.handle_trigger('tee', T0)
    assert core.handle_trigger('tee', T0) == []
    assert core.handle_trigger('hog_close', T0 + 3 * S)
    assert core.handle_trigger('hog_close', T0 + 3 * S) == []
    assert len(core.history) == 1


def test_resent_trigger_does_not_start_a_new_run_after_rearm():
    core = armed_core()
    core.handle_trigger('tee', T0)
    core.arm()  # rearm, e.g. accidental trigger
    assert core.state == SystemState.ARMED
    # A late copy of the same trigger must not start measuring again
    assert core.handle_trigger('tee', T0) == []
    assert core.state == SystemState.ARMED


def test_second_trigger_from_same_sensor_is_ignored():
    core = armed_core()
    core.handle_trigger('tee', T0)
    # e.g. the thrower's foot crossing the beam after the stone
    assert core.handle_trigger('tee', T0 + S // 2) == []
    core.handle_trigger('hog_close', T0 + 3 * S)
    assert core.history[0].tee_to_hog_close_ms == 3000.0


def test_only_tee_starts_a_measurement_when_one_way():
    core = armed_core(two_way=False)
    # e.g. a sweeper walking across the hog lines before the stone is thrown
    assert core.handle_trigger('hog_close', T0) == []
    assert core.handle_trigger('hog_far', T0 + S // 2) == []
    assert core.state == SystemState.ARMED
    # the stone is then measured normally
    core.handle_trigger('tee', T0 + S)
    core.handle_trigger('hog_close', T0 + 4 * S)
    assert core.state == SystemState.COMPLETED
    assert core.history[0].tee_to_hog_close_ms == 3000.0


def test_hog_close_timestamp_before_tee_is_ignored():
    core = armed_core()
    core.handle_trigger('tee', T0)
    assert core.handle_trigger('hog_close', T0 - S) == []
    assert core.state == SystemState.MEASURING


def test_hog_far_before_hog_close_is_ignored():
    core = armed_core(two_way=False)
    core.handle_trigger('tee', T0)
    assert core.handle_trigger('hog_far', T0 + S) == []
    assert core.session.hog_far_time_ns is None


def test_hog_far_timestamp_before_hog_close_is_ignored():
    core = armed_core()
    core.handle_trigger('tee', T0)
    core.handle_trigger('hog_close', T0 + 3 * S)
    assert core.handle_trigger('hog_far', T0 + 2 * S) == []
    assert core.history[0].hog_to_hog_ms is None


def test_only_first_hog_far_counts():
    core = TimingCore()
    run_stone(core, 3.0, 10.0)
    assert core.handle_trigger('hog_far', T0 + 20 * S) == []
    assert core.history[0].hog_to_hog_ms == 10000.0


def test_late_hog_far_after_rearm_completes_the_previous_run():
    core = TimingCore()
    run_stone(core, 3.0)
    core.arm()  # rearmed while the stone is still travelling
    events = core.handle_trigger('hog_far', T0 + 13 * S)
    assert kinds(events) == [EventKind.HOG_HOG]
    assert events[0].value == 10000.0
    assert core.state == SystemState.ARMED
    assert core.history[0].hog_to_hog_ms == 10000.0
    assert core.previous.hog_to_hog_ms == 10000.0
    # The next stone is still measured
    core.handle_trigger('tee', T0 + 60 * S)
    core.handle_trigger('hog_close', T0 + 63 * S)
    assert len(core.history) == 2


def test_late_hog_far_while_next_stone_is_measuring():
    core = TimingCore()
    run_stone(core, 3.0)
    core.arm()
    core.handle_trigger('tee', T0 + 8 * S)
    events = core.handle_trigger('hog_far', T0 + 13 * S)
    assert kinds(events) == [EventKind.HOG_HOG]
    assert core.state == SystemState.MEASURING
    assert core.session.hog_far_time_ns is None
    assert core.history[0].hog_to_hog_ms == 10000.0


def test_previous_run_is_kept_across_rearm():
    core = TimingCore()
    assert core.state_dict()['previous'] is None
    run_stone(core, 3.0, 10.0)
    core.arm()
    state = core.state_dict()
    assert state['session']['tee_to_hog_close_ms'] is None
    assert state['previous']['tee_to_hog_close_ms'] == 3000.0
    assert state['previous']['hog_to_hog_ms'] == 10000.0

    # A misfire that is rearmed away doesn't replace it
    core.handle_trigger('tee', T0 + 100 * S)
    core.arm()
    assert core.state_dict()['previous']['tee_to_hog_close_ms'] == 3000.0

    # The next real run does
    run_stone(core, 3.3, start=T0 + 200 * S)
    core.arm()
    assert core.state_dict()['previous']['tee_to_hog_close_ms'] == 3300.0


def test_deleting_the_previous_runs_record_stops_showing_it():
    core = TimingCore()
    run_stone(core, 3.0)
    core.arm()
    core.delete_record(core.history[0].id)
    assert core.previous is None


def test_abort_measurement_returns_to_armed():
    core = armed_core()
    core.handle_trigger('tee', T0)
    token = core.measurement_token
    assert kinds(core.abort_measurement(token)) == [EventKind.MEASUREMENT_ABORTED]
    assert core.state == SystemState.ARMED
    assert core.session.tee_time_ns is None
    # and the next stone is measured
    core.handle_trigger('tee', T0 + 20 * S)
    core.handle_trigger('hog_close', T0 + 23 * S)
    assert core.history[0].tee_to_hog_close_ms == 3000.0


def test_abort_measurement_only_applies_to_the_run_it_was_meant_for():
    core = armed_core()
    core.handle_trigger('tee', T0)
    stale = core.measurement_token
    core.handle_trigger('hog_close', T0 + 3 * S)
    assert core.abort_measurement(stale) == []  # completed in time
    core.arm()
    core.handle_trigger('tee', T0 + 20 * S)
    assert core.abort_measurement(stale) == []  # a newer run
    assert core.state == SystemState.MEASURING


def test_give_up_final_marks_record_missed():
    core = TimingCore()
    run_stone(core, 3.0)
    record = core.history[0]
    assert core.state_dict()['session']['waiting_for_hog_far'] is True
    assert record.to_dict()['final_missed'] is False

    assert kinds(core.give_up_final(record.id)) == [EventKind.FINAL_MISSED]
    assert record.final_missed is True
    assert core.state_dict()['session']['waiting_for_hog_far'] is False
    assert core.give_up_final(record.id) == []
    # too late now
    assert core.handle_trigger('hog_far', T0 + 40 * S) == []
    assert record.hog_to_hog_ms is None


def test_give_up_final_is_a_noop_after_hog_far_arrived():
    core = TimingCore()
    run_stone(core, 3.0, 10.0)
    assert core.give_up_final(core.history[0].id) == []
    assert core.history[0].final_missed is False


def test_give_up_final_applies_to_previous_run_after_rearm():
    core = TimingCore()
    run_stone(core, 3.0)
    record_id = core.history[0].id
    core.arm()
    assert kinds(core.give_up_final(record_id)) == [EventKind.FINAL_MISSED]
    # A far-hog trigger now is no longer that stone
    core.handle_trigger('hog_far', T0 + 40 * S)
    assert core.history[0].hog_to_hog_ms is None
    assert core.history[0].final_missed is True


# --- stones thrown from the far end ("reverse": hog_far → hog_close → tee) ---

def run_reverse_stone(core, hog_hog_s=10.0, hog_tee_s=None, start=T0):
    core.arm()
    core.handle_trigger('hog_far', start)
    core.handle_trigger('hog_close', start + int(hog_hog_s * S))
    if hog_tee_s is not None:
        core.handle_trigger('tee', start + int((hog_hog_s + hog_tee_s) * S))


def test_reverse_run():
    core = armed_core()

    events = core.handle_trigger('hog_far', T0)
    assert kinds(events) == [EventKind.MEASURING_STARTED]
    assert events[0].direction == 'reverse'
    assert core.state == SystemState.MEASURING

    events = core.handle_trigger('hog_close', T0 + 10 * S)
    assert kinds(events) == [EventKind.HOG_HOG]
    assert events[0].value == 10000.0
    assert events[0].final is False
    assert core.state == SystemState.COMPLETED
    record = core.history[0]
    assert record.direction == 'reverse'
    assert record.hog_to_hog_ms == 10000.0
    assert record.tee_to_hog_close_ms is None
    assert core.state_dict()['session']['waiting_for_tee'] is True
    assert core.state_dict()['session']['waiting_for_hog_far'] is False

    events = core.handle_trigger('tee', T0 + 14 * S)
    assert kinds(events) == [EventKind.HOG_TEE]
    assert events[0].value == 4000.0
    assert events[0].final is True
    assert record.hog_to_tee_ms == 4000.0
    assert record.total_ms == 14000.0
    assert core.state_dict()['session']['waiting_for_tee'] is False


def test_reverse_stone_that_stops_before_the_tee_line():
    core = TimingCore()
    run_reverse_stone(core, 11.0)
    record = core.history[0]
    assert kinds(core.give_up_final(record.id)) == [EventKind.FINAL_MISSED]
    assert record.final_missed is True
    assert record.hog_to_hog_ms == 11000.0
    assert core.handle_trigger('tee', T0 + 30 * S) == []
    assert record.hog_to_tee_ms is None


def test_reverse_stone_that_never_reaches_near_hog_is_aborted():
    core = armed_core()
    core.handle_trigger('hog_far', T0)
    assert kinds(core.abort_measurement(core.measurement_token)) == [EventKind.MEASUREMENT_ABORTED]
    assert core.state == SystemState.ARMED
    assert core.history == []


def test_tee_trigger_takes_over_a_pending_reverse_run():
    core = armed_core()
    core.handle_trigger('hog_far', T0)  # someone crossed the far hog line
    events = core.handle_trigger('tee', T0 + 5 * S)  # then a stone is thrown from the near end
    assert kinds(events) == [EventKind.MEASURING_STARTED]
    assert events[0].direction == 'forward'
    assert core.measurement_token == 2
    core.handle_trigger('hog_close', T0 + 8 * S)
    record = core.history[0]
    assert record.direction == 'forward'
    assert record.tee_to_hog_close_ms == 3000.0


def test_far_hog_trigger_does_not_take_over_a_forward_run():
    core = armed_core()
    core.handle_trigger('tee', T0)
    assert core.handle_trigger('hog_far', T0 + S) == []
    core.handle_trigger('hog_close', T0 + 3 * S)
    assert core.history[0].direction == 'forward'


def test_late_tee_after_rearm_completes_the_previous_reverse_run():
    core = TimingCore()
    run_reverse_stone(core, 10.0)
    core.arm()  # rearmed while the stone is still on its way to the tee line
    events = core.handle_trigger('tee', T0 + 14 * S)
    assert kinds(events) == [EventKind.HOG_TEE]
    assert core.state == SystemState.ARMED  # not mistaken for a new forward stone
    assert core.history[0].hog_to_tee_ms == 4000.0
    # once that run is closed, tee starts forward runs again
    events = core.handle_trigger('tee', T0 + 60 * S)
    assert kinds(events) == [EventKind.MEASURING_STARTED]


def test_directions_can_alternate():
    core = TimingCore()
    run_stone(core, 3.0, 10.0, start=T0)
    run_reverse_stone(core, 11.0, 4.0, start=T0 + 100 * S)
    run_stone(core, 3.2, 12.0, start=T0 + 200 * S)
    assert [r.direction for r in core.history] == ['forward', 'reverse', 'forward']
    assert [r.final_missed for r in core.history] == [False, False, False]


def test_reverse_record_round_trips():
    core = TimingCore()
    run_reverse_stone(core, 11.0, 4.0)
    restored = TimingRecord.from_dict(core.history_dicts()[0])
    assert restored == core.history[0]


def test_reverse_suspect_flags():
    core = armed_core()
    core.handle_trigger('hog_far', T0, suspect=True)
    core.handle_trigger('hog_close', T0 + 10 * S)
    record = core.history[0]
    assert record.hog_hog_suspect is True
    assert record.tee_hog_suspect is False
    core.handle_trigger('tee', T0 + 14 * S, suspect=True)
    assert record.tee_hog_suspect is True


def test_suspect_triggers_mark_the_record():
    core = armed_core()
    core.handle_trigger('tee', T0, suspect=True)
    core.handle_trigger('hog_close', T0 + 3 * S)
    record = core.history[0]
    assert record.tee_hog_suspect is True
    assert record.hog_hog_suspect is False
    assert core.state_dict()['session']['tee_hog_suspect'] is True
    core.handle_trigger('hog_far', T0 + 13 * S, suspect=True)
    assert record.hog_hog_suspect is True


def test_rearm_while_measuring_resets_session():
    core = armed_core()
    core.handle_trigger('tee', T0)
    assert kinds(core.arm()) == [EventKind.ARMED]
    assert core.session.tee_time_ns is None
    assert core.state == SystemState.ARMED


def test_hog_far_does_not_update_wrong_record_after_delete():
    core = TimingCore()
    run_stone(core, 3.0, start=T0)
    run_stone(core, 3.2, start=T0 + 100 * S)
    current_id = core.history[0].id
    assert core.delete_record(current_id)
    events = core.handle_trigger('hog_far', T0 + 115 * S)
    # The time is still reported for the session, but the remaining (older) record is untouched
    assert kinds(events) == [EventKind.HOG_HOG]
    assert len(core.history) == 1
    assert core.history[0].hog_to_hog_ms is None


def test_measurement_token_increments_per_run():
    core = TimingCore()
    run_stone(core, start=T0)
    run_stone(core, start=T0 + 100 * S)
    assert core.measurement_token == 2


def test_history_is_newest_first_and_capped():
    core = TimingCore(max_history=3)
    for i in range(5):
        run_stone(core, 3.0 + i / 10, start=T0 + i * 100 * S)
    assert [r.id for r in core.history] == [5, 4, 3]


def test_history_restored_continues_ids():
    core = TimingCore()
    run_stone(core, 3.0, 10.0)
    run_stone(core, 3.1, start=T0 + 100 * S)
    restored = [TimingRecord.from_dict(d) for d in core.history_dicts()]
    # The run still waiting for hog_far comes back as "didn't reach": nothing will complete it
    assert restored[0].final_missed is True
    core.give_up_final(core.history[0].id)
    assert restored == core.history

    core2 = TimingCore(history=restored)
    run_stone(core2, 3.2, start=T0 + 200 * S)
    assert [r.id for r in core2.history] == [3, 2, 1]


def test_clear_history_does_not_reuse_ids():
    core = TimingCore()
    run_stone(core)
    core.clear_history()
    assert core.previous is None
    run_stone(core, start=T0 + 100 * S)
    assert [r.id for r in core.history] == [2]


def test_unknown_device_is_ignored():
    core = armed_core()
    assert core.handle_trigger('bogus', T0) == []
    assert core.state == SystemState.ARMED
