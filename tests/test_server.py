"""Tests for the server wrapper: API, persistence, UDP handling, clock check."""

import json
import socket
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import main
from main import Settings, StoneTimerServer, create_app, spoken_time

S = 1_000_000_000
T0 = 1_700_000_000 * S
ADDR = ('192.168.50.11', 40000)


def make_config(**server_overrides):
    server = {
        'host': '127.0.0.1',
        'http_port': 8080,
        'udp_port': 0,  # any free port
        'enable_speech': False,
    }
    server.update(server_overrides)
    return {'device_id': 'hog_close', 'gpio': {'sensor_pin': 17, 'debounce_ms': 50}, 'server': server}


@pytest.fixture
def server(tmp_path):
    return StoneTimerServer(config=make_config(), data_dir=tmp_path)


@pytest.fixture
def client(server):
    with TestClient(create_app(server)) as c:
        yield c


def run_stone(server, tee_hog_s=3.0, hog_hog_s=None, start=T0):
    server.arm()
    server.handle_trigger('tee', start)
    server.handle_trigger('hog_close', start + int(tee_hog_s * S))
    if hog_hog_s is not None:
        server.handle_trigger('hog_far', start + int((tee_hog_s + hog_hog_s) * S))


def datagram(**payload) -> bytes:
    return json.dumps(payload).encode()


# --- speech formatting -----------------------------------------------------

@pytest.mark.parametrize("ms, expected", [
    (3180, "3 point 18"),
    (3100, "3 point 10"),
    (3060, "3 point oh 6"),
    (3000, "3 point 00"),
    (12345, "12 point 35"),
])
def test_spoken_time(ms, expected):
    assert spoken_time(ms) == expected


# --- API ---------------------------------------------------------------------

def test_arm_disarm_and_status(client):
    assert client.get('/api/status').json()['state'] == 'idle'
    assert client.post('/api/arm').json() == {'success': True, 'state': 'armed'}
    assert client.post('/api/arm').json() == {'success': False, 'state': 'armed'}
    assert client.post('/api/disarm').json() == {'success': True, 'state': 'idle'}


def test_run_shows_up_in_api(client, server):
    run_stone(server, 3.05, 10.5)
    status = client.get('/api/status').json()
    assert status['state'] == 'completed'
    assert status['session']['tee_to_hog_close_ms'] == pytest.approx(3050)
    assert client.get('/api/current').json()['hog_to_hog_ms'] == pytest.approx(10500)

    times = client.get('/api/times').json()
    assert len(times) == 1
    assert times[0]['tee_to_hog_close_ms'] == pytest.approx(3050)
    assert times[0]['total_ms'] == pytest.approx(13550)


def test_delete_and_clear_history(client, server):
    run_stone(server, start=T0)
    run_stone(server, start=T0 + 100 * S)
    first_id = client.get('/api/times').json()[-1]['id']
    assert client.delete(f'/api/times/{first_id}').json() == {'success': True}
    assert client.delete(f'/api/times/{first_id}').json() == {'success': False}
    assert len(client.get('/api/times').json()) == 1
    assert client.post('/api/clear').json() == {'success': True}
    assert client.get('/api/times').json() == []


def test_sensors_endpoint_shape(client):
    data = client.get('/api/sensors').json()
    assert [s['device_id'] for s in data['sensors']] == ['tee', 'hog_close', 'hog_far']
    assert [s['status'] for s in data['sensors']] == ['offline', 'local', 'offline']


# --- settings ----------------------------------------------------------------

def test_partial_settings_update_keeps_other_values(client, server):
    full = {
        'speech_enabled': True, 'speak_ready': False, 'speak_tee_hog': True,
        'speak_hog_hog': True, 'auto_rearm_enabled': True, 'auto_rearm_after_s': 90,
        'two_way_enabled': True, 'speaker_volume': None,
    }
    assert client.post('/api/settings', json=full).status_code == 200
    assert client.get('/api/settings').json() == full

    # Leaving keys out must not reset them
    assert client.post('/api/settings', json={'speak_hog_hog': False}).status_code == 200
    assert client.get('/api/settings').json() == {**full, 'speak_hog_hog': False}


def test_settings_clamp_and_validate(client):
    client.post('/api/settings', json={'auto_rearm_after_s': 999999})
    assert client.get('/api/settings').json()['auto_rearm_after_s'] == 30 * 60
    client.post('/api/settings', json={'auto_rearm_after_s': -5})
    assert client.get('/api/settings').json()['auto_rearm_after_s'] == 0
    # iOS sends seconds as a float
    client.post('/api/settings', json={'auto_rearm_after_s': 90.0})
    assert client.get('/api/settings').json()['auto_rearm_after_s'] == 90

    before = client.get('/api/settings').json()
    assert client.post('/api/settings', json={'speech_enabled': 'banana'}).status_code == 422
    assert client.get('/api/settings').json() == before


def test_settings_persist_across_restart(tmp_path):
    first = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    first.update_settings(main.SettingsUpdate(speech_enabled=True, auto_rearm_after_s=300))
    second = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    assert second.settings.speech_enabled is True
    assert second.settings.auto_rearm_after_s == 300


def test_settings_defaults_come_from_config(tmp_path):
    config = make_config(enable_speech=True, speech={'speak_hog_hog': True},
                         auto_rearm={'enabled': True, 'after_s': 45})
    server = StoneTimerServer(config=config, data_dir=tmp_path)
    assert server.settings == Settings(speech_enabled=True, speak_hog_hog=True,
                                       auto_rearm_enabled=True, auto_rearm_after_s=45)


def test_corrupt_runtime_settings_are_ignored(tmp_path):
    (tmp_path / 'runtime_settings.json').write_text('{"speech_enabled": "banana"}')
    server = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    assert server.settings == Settings()


# --- history persistence -------------------------------------------------------

def test_history_persists_across_restart(tmp_path):
    first = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    run_stone(first, 3.0, 10.0, start=T0)
    run_stone(first, 3.2, start=T0 + 100 * S)

    second = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    # The run that was still waiting for hog_far is closed by the restart
    expected = first.get_history()
    expected[0]['final_missed'] = True
    assert second.get_history() == expected
    assert second.get_history()[1]['hog_to_hog_ms'] == pytest.approx(10000)

    run_stone(second, 3.4, start=T0 + 200 * S)
    assert [r['id'] for r in second.get_history()] == [3, 2, 1]


def test_clear_history_is_persisted(tmp_path):
    first = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    run_stone(first)
    first.clear_history()
    assert StoneTimerServer(config=make_config(), data_dir=tmp_path).get_history() == []


def test_corrupt_history_file_is_ignored(tmp_path):
    (tmp_path / 'history.json').write_text('{not json')
    server = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    assert server.get_history() == []
    run_stone(server)
    assert len(server.get_history()) == 1


# --- UDP handling ----------------------------------------------------------------

@pytest.mark.parametrize("data", [
    b'\xff\xfe not utf-8',
    b'not json',
    b'[1, 2, 3]',
    b'"just a string"',
    b'null',
    datagram(type='trigger'),
    datagram(type='trigger', device_id='tee', timestamp_ns='soon'),
    datagram(type='trigger', device_id=['tee'], timestamp_ns=T0),
    datagram(type='trigger', device_id='bogus', timestamp_ns=T0),
    datagram(type='something_else', device_id='tee'),
])
def test_malformed_datagrams_are_ignored(server, data):
    server.arm()
    server._handle_datagram(data, ADDR, T0)
    assert server.state.value == 'armed'


def test_trigger_datagrams_drive_a_measurement(server):
    server.arm()
    for _ in range(3):  # sensors send each trigger several times
        server._handle_datagram(datagram(type='trigger', device_id='tee', timestamp_ns=T0), ADDR, T0)
    for _ in range(3):
        server._handle_datagram(
            datagram(type='trigger', device_id='hog_close', timestamp_ns=T0 + 3 * S), ADDR, T0)
    history = server.get_history()
    assert len(history) == 1
    assert history[0]['tee_to_hog_close_ms'] == pytest.approx(3000)


def test_udp_listener_survives_bad_input(client, server):
    """End to end over a real socket: garbage first, then a valid run."""
    port = server.udp_socket.getsockname()[1]
    server.arm()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for bad in (b'\xff\xfe', b'[1]', b'{', datagram(type='trigger', device_id=5, timestamp_ns=1)):
            sock.sendto(bad, ('127.0.0.1', port))
        sock.sendto(datagram(type='trigger', device_id='tee', timestamp_ns=T0), ('127.0.0.1', port))
        sock.sendto(datagram(type='trigger', device_id='hog_close', timestamp_ns=T0 + 3 * S),
                    ('127.0.0.1', port))
    finally:
        sock.close()

    deadline = time.time() + 2
    while time.time() < deadline and server.state.value != 'completed':
        time.sleep(0.01)
    assert server._udp_thread.is_alive()
    assert server.state.value == 'completed'


# --- sensor liveness and clock check -------------------------------------------

def heartbeat(server, device_id, offset_ms, delay_ms=2.0):
    """Deliver a heartbeat from a sensor whose clock is offset_ms behind the server's."""
    now_ns = time.time_ns()
    sent_ns = now_ns - int(offset_ms * 1e6)
    server._handle_datagram(
        datagram(type='heartbeat', device_id=device_id, timestamp_ns=sent_ns),
        ADDR, now_ns + int(delay_ms * 1e6))


def sensor(server, device_id):
    return next(s for s in server.get_sensors_status()['sensors'] if s['device_id'] == device_id)


def test_heartbeat_marks_sensor_online_with_good_clock(server):
    heartbeat(server, 'tee', offset_ms=0)
    status = sensor(server, 'tee')
    assert status['status'] == 'online'
    assert status['clock_ok'] is True
    assert status['clock_offset_ms'] == pytest.approx(2.0, abs=0.2)
    assert status['ip'] == ADDR[0]


@pytest.mark.parametrize("offset_ms", [500, -500])
def test_clock_skew_is_flagged(server, offset_ms):
    heartbeat(server, 'hog_far', offset_ms=offset_ms)
    status = sensor(server, 'hog_far')
    assert status['status'] == 'online'
    assert status['clock_ok'] is False


def test_network_delay_spikes_do_not_flag_clock(server):
    for delay_ms in (2, 180, 3, 250):
        heartbeat(server, 'tee', offset_ms=0, delay_ms=delay_ms)
    assert sensor(server, 'tee')['clock_ok'] is True


def test_clock_recovers_after_sync(server):
    for _ in range(3):
        heartbeat(server, 'tee', offset_ms=-400)
    assert sensor(server, 'tee')['clock_ok'] is False
    for _ in range(6):  # old samples age out of the window
        heartbeat(server, 'tee', offset_ms=0)
    assert sensor(server, 'tee')['clock_ok'] is True


def test_sensor_times_out(server):
    heartbeat(server, 'tee', offset_ms=0)
    server.sensor_last_seen['tee']['last_seen_ts'] -= server.sensor_timeout_s + 1
    status = sensor(server, 'tee')
    assert status['status'] == 'offline'
    assert status['clock_ok'] is None


# --- WebSocket -----------------------------------------------------------------

def receive_until(ws, msg_type, predicate=lambda data: True, limit=20):
    for _ in range(limit):
        message = ws.receive_json()
        if message['type'] == msg_type and predicate(message['data']):
            return message['data']
    raise AssertionError(f"no matching {msg_type} message")


def test_websocket_sends_snapshot_on_connect(client):
    with client.websocket_connect('/ws') as ws:
        types = [ws.receive_json()['type'] for _ in range(4)]
    assert types == ['state_update', 'history', 'sensors', 'settings']


def test_websocket_pushes_state_history_and_settings(client, server):
    with client.websocket_connect('/ws') as ws:
        for _ in range(4):
            ws.receive_json()

        ws.send_json({'type': 'arm'})
        receive_until(ws, 'state_update', lambda d: d['state'] == 'armed')

        server.handle_trigger('tee', T0)
        receive_until(ws, 'state_update', lambda d: d['state'] == 'measuring')
        server.handle_trigger('hog_close', T0 + 3 * S)
        receive_until(ws, 'state_update', lambda d: d['state'] == 'completed')
        history = receive_until(ws, 'history')
        assert history[0]['tee_to_hog_close_ms'] == pytest.approx(3000)

        server.handle_trigger('hog_far', T0 + 13 * S)
        history = receive_until(ws, 'history')
        assert history[0]['hog_to_hog_ms'] == pytest.approx(10000)

        client.post('/api/settings', json={'speak_hog_hog': True})
        assert receive_until(ws, 'settings')['speak_hog_hog'] is True

        client.post('/api/clear')
        assert receive_until(ws, 'history') == []


def test_websocket_ignores_garbage(client):
    with client.websocket_connect('/ws') as ws:
        for _ in range(4):
            ws.receive_json()
        ws.send_text('not json')
        ws.send_text('[1, 2]')
        ws.send_json({'type': 'arm'})
        receive_until(ws, 'state_update', lambda d: d['state'] == 'armed')


def test_sensor_status_change_is_pushed(client, server):
    with client.websocket_connect('/ws') as ws:
        for _ in range(4):
            ws.receive_json()
        heartbeat(server, 'tee', offset_ms=0)
        data = receive_until(ws, 'sensors')
        assert data['sensors'][0]['status'] == 'online'


# --- timers: misfire, far hog timeout, auto-rearm ---------------------------------

def wait_for(predicate, timeout_s=2.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_misfire_returns_to_armed(client, server):
    server.misfire_timeout_s = 0.05
    server.arm()
    server.handle_trigger('tee', T0)
    assert server.state.value == 'measuring'
    assert wait_for(lambda: server.state.value == 'armed')
    assert server.get_history() == []


def test_misfire_timer_does_not_abort_a_real_run(client, server):
    server.misfire_timeout_s = 0.1
    run_stone(server)
    time.sleep(0.25)
    assert server.state.value == 'completed'


def test_far_hog_timeout_marks_record(client, server):
    server.hog_far_timeout_s = 0.05
    run_stone(server)
    assert server.get_history()[0]['final_missed'] is False
    assert wait_for(lambda: server.get_history()[0]['final_missed'])
    assert server.state.value == 'completed'  # auto-rearm is off


def test_far_hog_timeout_survives_manual_rearm(client, server):
    server.hog_far_timeout_s = 0.1
    run_stone(server)
    server.arm()
    assert wait_for(lambda: server.get_history()[0]['final_missed'])
    assert server.state.value == 'armed'


def test_auto_rearm_after_far_hog(client, server):
    server.settings = Settings(auto_rearm_enabled=True, auto_rearm_after_s=0)
    run_stone(server)
    time.sleep(0.15)
    assert server.state.value == 'completed'  # still waiting for the far hog
    server.handle_trigger('hog_far', T0 + 13 * S)
    assert wait_for(lambda: server.state.value == 'armed')
    # the time stays available for display
    assert server.get_state()['previous']['hog_to_hog_ms'] == pytest.approx(10000)


def test_auto_rearm_when_stone_stops_short(client, server):
    server.settings = Settings(auto_rearm_enabled=True, auto_rearm_after_s=0)
    server.hog_far_timeout_s = 0.05
    run_stone(server)
    assert wait_for(lambda: server.state.value == 'armed')
    assert server.get_history()[0]['final_missed'] is True


def test_no_auto_rearm_when_disabled(client, server):
    run_stone(server, 3.0, 10.0)
    time.sleep(0.15)
    assert server.state.value == 'completed'


# --- stones from the far end --------------------------------------------------------

def run_reverse_stone(server, hog_hog_s=10.0, hog_tee_s=None, start=T0):
    server.core.two_way = True
    server.arm()
    server.handle_trigger('hog_far', start)
    server.handle_trigger('hog_close', start + int(hog_hog_s * S))
    if hog_tee_s is not None:
        server.handle_trigger('tee', start + int((hog_hog_s + hog_tee_s) * S))


def test_reverse_run_shows_up_in_api(client, server):
    run_reverse_stone(server, 10.0, 4.0)
    record = client.get('/api/times').json()[0]
    assert record['direction'] == 'reverse'
    assert record['tee_to_hog_close_ms'] is None
    assert record['hog_to_hog_ms'] == pytest.approx(10000)
    assert record['hog_to_tee_ms'] == pytest.approx(4000)
    session = client.get('/api/status').json()['session']
    assert session['direction'] == 'reverse'
    assert session['hog_to_tee_ms'] == pytest.approx(4000)
    assert 'reverse,,10.000,4.000,14.000,1' in client.get('/api/times.csv').text


def test_two_way_is_off_until_enabled(client, server):
    server.arm()
    server.handle_trigger('hog_far', T0)
    assert server.state.value == 'armed'
    assert client.post('/api/settings', json={'two_way_enabled': True}).status_code == 200
    server.handle_trigger('hog_far', T0 + S)
    assert server.state.value == 'measuring'


def test_two_way_setting_survives_restart(tmp_path):
    first = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    assert first.core.two_way is False
    first.update_settings(main.SettingsUpdate(two_way_enabled=True))
    second = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    assert second.core.two_way is True


def test_reverse_run_is_not_aborted_by_the_short_misfire_timeout(client, server):
    server.misfire_timeout_s = 0.05   # tee → near hog
    server.hog_far_timeout_s = 0.6    # far hog → near hog
    server.core.two_way = True
    server.arm()
    server.handle_trigger('hog_far', T0)
    time.sleep(0.25)
    assert server.state.value == 'measuring'
    assert wait_for(lambda: server.state.value == 'armed')


def test_reverse_stone_stopping_short_of_tee_line(client, server):
    server.settings = Settings(auto_rearm_enabled=True, auto_rearm_after_s=0)
    server.hog_tee_timeout_s = 0.05
    run_reverse_stone(server, 11.0)
    assert wait_for(lambda: server.state.value == 'armed')
    assert server.get_history()[0]['final_missed'] is True


def spoken_for(server, monkeypatch, settings, run):
    spoken = []
    monkeypatch.setattr(main.os.path, 'exists', lambda path: False)
    monkeypatch.setattr(main.subprocess, 'Popen', lambda cmd, **kwargs: spoken.append(cmd[-1]))
    server.settings = settings
    run(server)
    return [text for text in spoken if text != 'ready to go']


def test_speech_for_forward_run(server, monkeypatch):
    settings = Settings(speech_enabled=True, speak_tee_hog=True, speak_hog_hog=False)
    assert spoken_for(server, monkeypatch, settings, lambda s: run_stone(s, 3.0, 10.0)) == ['3 point 00']


def test_speech_for_reverse_run_announces_hog_hog_as_the_main_time(server, monkeypatch):
    settings = Settings(speech_enabled=True, speak_tee_hog=True, speak_hog_hog=False)
    assert spoken_for(server, monkeypatch, settings,
                      lambda s: run_reverse_stone(s, 10.5, 4.0)) == ['10 point 50']


# --- suspect records ----------------------------------------------------------------

def test_run_with_skewed_tee_clock_is_marked(server):
    heartbeat(server, 'tee', offset_ms=300)
    run_stone(server, 3.0, 10.0)
    record = server.get_history()[0]
    assert record['tee_hog_suspect'] is True
    assert record['hog_hog_suspect'] is False


def test_run_with_good_clocks_is_not_marked(server):
    heartbeat(server, 'tee', offset_ms=0)
    heartbeat(server, 'hog_far', offset_ms=0)
    run_stone(server, 3.0, 10.0)
    record = server.get_history()[0]
    assert record['tee_hog_suspect'] is False
    assert record['hog_hog_suspect'] is False


# --- beam state -----------------------------------------------------------------------

def test_beam_state_follows_messages(server):
    now = time.time_ns()
    assert sensor(server, 'tee')['beam_blocked'] is None
    server._handle_datagram(
        datagram(type='heartbeat', device_id='tee', timestamp_ns=now, beam_blocked=False), ADDR, now)
    assert sensor(server, 'tee')['beam_blocked'] is False
    server._handle_datagram(datagram(type='trigger', device_id='tee', timestamp_ns=now), ADDR, now)
    assert sensor(server, 'tee')['beam_blocked'] is True
    assert sensor(server, 'tee')['beam_stuck'] is False
    server._handle_datagram(
        datagram(type='beam', device_id='tee', blocked=False, timestamp_ns=now), ADDR, now)
    assert sensor(server, 'tee')['beam_blocked'] is False


def beam_heartbeat(server, device_id='tee', blocked=False):
    now = time.time_ns()
    server._handle_datagram(
        datagram(type='heartbeat', device_id=device_id, timestamp_ns=now, beam_blocked=blocked), ADDR, now)


def test_trigger_from_sensor_without_beam_reports_is_not_shown_as_blocked(server):
    # Older sensor software and the simulator never say when the beam is restored
    heartbeat(server, 'tee', offset_ms=0)
    now = time.time_ns()
    server._handle_datagram(datagram(type='trigger', device_id='tee', timestamp_ns=now), ADDR, now)
    assert sensor(server, 'tee')['beam_blocked'] is None


def test_beam_blocked_for_a_while_is_stuck(server):
    beam_heartbeat(server)
    now = time.time_ns()
    server._handle_datagram(datagram(type='trigger', device_id='tee', timestamp_ns=now), ADDR, now)
    server.sensor_last_seen['tee']['beam_since'] -= main.BEAM_STUCK_AFTER_S + 1
    assert sensor(server, 'tee')['beam_stuck'] is True


def test_heartbeat_without_beam_state_is_unknown(server):
    heartbeat(server, 'tee', offset_ms=0)  # older sensor software
    assert sensor(server, 'tee')['beam_blocked'] is None
    assert sensor(server, 'tee')['beam_stuck'] is False


def test_local_beam_state(server):
    assert sensor(server, 'hog_close')['beam_blocked'] is None
    server._set_local_beam(True)
    assert sensor(server, 'hog_close')['beam_blocked'] is True
    server.local_beam['since'] -= main.BEAM_STUCK_AFTER_S + 1
    assert sensor(server, 'hog_close')['beam_stuck'] is True
    server._set_local_beam(False)
    assert sensor(server, 'hog_close')['beam_stuck'] is False


def test_beam_change_is_pushed_immediately(client, server):
    with client.websocket_connect('/ws') as ws:
        for _ in range(4):
            ws.receive_json()
        beam_heartbeat(server)
        now = time.time_ns()
        server._handle_datagram(datagram(type='trigger', device_id='tee', timestamp_ns=now), ADDR, now)
        data = receive_until(ws, 'sensors', lambda d: d['sensors'][0]['beam_blocked'] is True)
        assert data['sensors'][0]['device_id'] == 'tee'


# --- CSV export, deleting records ------------------------------------------------------

def test_csv_export(client, server):
    server.hog_far_timeout_s = 0.05
    run_stone(server, 3.0, 10.0, start=T0)
    run_stone(server, 3.25, start=T0 + 100 * S)
    assert wait_for(lambda: server.get_history()[0]['final_missed'])

    response = client.get('/api/times.csv')
    assert response.headers['content-type'].startswith('text/csv')
    assert 'attachment' in response.headers['content-disposition']
    rows = [line.split(',') for line in response.text.strip().splitlines()]
    assert rows[0][:8] == ['id', 'timestamp', 'direction', 'tee_hog_s', 'hog_hog_s', 'hog_tee_s',
                           'total_s', 'reached_last_sensor']
    # oldest first
    assert rows[1][0] == '1' and rows[1][2:8] == ['forward', '3.000', '10.000', '', '13.000', '1']
    assert rows[2][0] == '2' and rows[2][2:8] == ['forward', '3.250', '', '', '', '0']


def test_deleting_the_record_on_screen_updates_state(client, server):
    run_stone(server)
    server.arm()
    record_id = server.get_history()[0]['id']
    assert server.get_state()['previous'] is not None
    assert client.delete(f'/api/times/{record_id}').json() == {'success': True}
    assert server.get_state()['previous'] is None


# --- speaker volume and test ------------------------------------------------------------

class FakeMixer:
    """Stands in for amixer so tests never touch a real sound card."""

    def __init__(self, controls=('PCM',), volume=40):
        self.controls = controls
        self.volume = volume
        self.calls = []

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        assert cmd[0] == 'amixer'
        out, code = '', 0
        if 'scontrols' in cmd:
            out = ''.join(f"Simple mixer control '{c}',0\n" for c in self.controls)
        elif 'sset' in cmd:
            self.volume = int(cmd[-1].rstrip('%'))
        elif 'sget' not in cmd:
            code = 1
        if 'sget' in cmd or 'sset' in cmd:
            out = f"  Mono: Playback -2000 [{self.volume}%] [-20.00dB] [on]\n"
        return main.subprocess.CompletedProcess(cmd, code, stdout=out, stderr='')


def test_speaker_volume_get_and_set(client, server, monkeypatch):
    mixer = FakeMixer()
    monkeypatch.setattr(main.subprocess, 'run', mixer.run)
    assert client.get('/api/speaker').json() == {'available': True, 'volume': 40}
    assert client.post('/api/speaker', json={'volume': 75}).json() == {
        'success': True, 'available': True, 'volume': 75}
    assert mixer.volume == 75
    assert server.settings.speaker_volume == 75
    assert client.post('/api/speaker', json={'volume': 150}).status_code == 422


def test_speaker_uses_card_from_alsa_device(tmp_path, monkeypatch):
    mixer = FakeMixer()
    monkeypatch.setattr(main.subprocess, 'run', mixer.run)
    server = StoneTimerServer(config=make_config(alsa_device='default:CARD=Headphones'), data_dir=tmp_path)
    assert server.get_speaker_volume() == 40
    assert all(cmd[:4] == ['amixer', '-M', '-c', 'Headphones'] for cmd in mixer.calls)


def test_speaker_unavailable_without_mixer(client, monkeypatch):
    def no_amixer(cmd, **kwargs):
        raise FileNotFoundError('amixer')
    monkeypatch.setattr(main.subprocess, 'run', no_amixer)
    assert client.get('/api/speaker').json() == {'available': False, 'volume': None}
    assert client.post('/api/speaker', json={'volume': 50}).json()['success'] is False


def test_saved_volume_is_applied_at_start(tmp_path, monkeypatch):
    mixer = FakeMixer()
    monkeypatch.setattr(main.subprocess, 'run', mixer.run)
    first = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    first.set_speaker_volume(60)
    mixer.volume = 10  # e.g. lost when power was cut
    second = StoneTimerServer(config=make_config(), data_dir=tmp_path)
    with TestClient(create_app(second)):
        pass
    assert mixer.volume == 60


def test_speech_test_speaks_even_when_disabled(client, server, monkeypatch):
    spoken = []
    monkeypatch.setattr(main.os.path, 'exists', lambda path: False)  # no Piper: espeak fallback
    monkeypatch.setattr(main.subprocess, 'Popen', lambda cmd, **kwargs: spoken.append(cmd))
    assert server.settings.speech_enabled is False
    server.arm()
    assert spoken == []
    assert client.post('/api/speaker/test').json() == {'success': True}
    assert len(spoken) == 1 and 'testing' in spoken[0][-1]


def test_websocket_ping(client, server, monkeypatch):
    monkeypatch.setattr(main, 'PING_INTERVAL_S', 0.0)
    with client.websocket_connect('/ws') as ws:
        for _ in range(4):
            ws.receive_json()
        for _ in range(20):
            if ws.receive_json()['type'] == 'ping':
                break
        else:
            raise AssertionError('no ping')


# --- local sensor status ---

def test_udp_trigger_for_the_local_sensor_does_not_make_it_offline(server, monkeypatch):
    # The simulator (or a stray packet) can send triggers as hog_close. It never
    # sends heartbeats, so it must not turn into a remote sensor that timed out.
    server._handle_datagram(datagram(type='trigger', device_id='hog_close', timestamp_ns=T0), ADDR, T0)
    now = time.time()
    monkeypatch.setattr(main.time, 'time', lambda: now + server.sensor_timeout_s + 5)
    assert sensor(server, 'hog_close')['status'] == 'local'


def test_first_sensor_is_labelled_back(server):
    assert sensor(server, 'tee')['label'] == 'Back'


# --- auto-rearm countdown ---

def test_state_has_rearm_countdown_only_while_one_is_pending(client, server):
    assert client.get('/api/status').json()['auto_rearm_in_s'] is None
    server.update_settings(main.SettingsUpdate(auto_rearm_enabled=True, auto_rearm_after_s=30))
    server.arm()
    run_stone(server, hog_hog_s=10.0)
    remaining = client.get('/api/status').json()['auto_rearm_in_s']
    assert 25 < remaining <= 30
    server.arm()
    assert client.get('/api/status').json()['auto_rearm_in_s'] is None


def test_no_rearm_countdown_when_disabled(client, server):
    server.arm()
    run_stone(server, hog_hog_s=10.0)
    assert client.get('/api/status').json()['auto_rearm_in_s'] is None


# --- clock correction from a browser ---

def test_browser_can_correct_an_untrusted_clock(client, server, monkeypatch):
    monkeypatch.setattr(server, '_system_clock_trusted', lambda: False)
    server.arm()
    run_stone(server, hog_hog_s=10.0)
    before = datetime.fromisoformat(client.get('/api/times').json()[0]['timestamp'])

    real = time.time() + 86400 * 300   # the Pi is 300 days behind
    response = client.post('/api/clock', json={'epoch_ms': int(real * 1000)}).json()
    assert response['accepted'] is True
    assert abs(server.epoch() - real) < 5
    # The run made before the correction is moved along; later ones use the new clock.
    after = datetime.fromisoformat(client.get('/api/times').json()[0]['timestamp'])
    assert abs((after - before).total_seconds() - 86400 * 300) < 5
    server.arm()
    run_stone(server, hog_hog_s=10.0, start=T0 + 60_000_000_000)
    newest = datetime.fromisoformat(client.get('/api/times').json()[0]['timestamp'])
    assert abs(newest.timestamp() - real) < 5


def test_clock_correction_leaves_records_from_earlier_sessions_alone(tmp_path, monkeypatch):
    first = main.StoneTimerServer(config=make_config(), data_dir=tmp_path)
    first.arm()
    run_stone(first, hog_hog_s=10.0)
    old = first.get_history()[0]['timestamp']

    second = main.StoneTimerServer(config=make_config(), data_dir=tmp_path)
    monkeypatch.setattr(second, '_system_clock_trusted', lambda: False)
    assert second.sync_clock(time.time() + 86400) is True
    assert second.get_history()[0]['timestamp'] == old


@pytest.mark.parametrize('trusted, ahead_s, accepted', [
    (True, 86400, False),    # chrony follows a real time source
    (False, 30, False),      # close enough already
    (False, -86400, False),  # a phone that is behind us is the one that is wrong
])
def test_clock_correction_is_refused(client, server, monkeypatch, trusted, ahead_s, accepted):
    monkeypatch.setattr(server, '_system_clock_trusted', lambda: trusted)
    response = client.post('/api/clock', json={'epoch_ms': int((time.time() + ahead_s) * 1000)}).json()
    assert response['accepted'] is accepted
    assert abs(server.epoch() - time.time()) < 5


def test_clock_is_trusted_when_chrony_cannot_be_asked(server, monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError('chronyc')
    monkeypatch.setattr(main.subprocess, 'run', missing)
    assert server._system_clock_trusted() is True


@pytest.mark.parametrize('stratum, trusted', [(3, True), (10, False), (0, False)])
def test_clock_trust_follows_chrony_stratum(server, monkeypatch, stratum, trusted):
    class Result:
        stdout = f'C0A80001,192.168.0.1,{stratum},1700000000.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,Normal\n'
    monkeypatch.setattr(main.subprocess, 'run', lambda *a, **k: Result())
    assert server._system_clock_trusted() is trusted


def test_changing_the_delay_restarts_a_running_countdown(client, server):
    server.update_settings(main.SettingsUpdate(auto_rearm_enabled=True, auto_rearm_after_s=120))
    server.arm()
    run_stone(server, hog_hog_s=10.0)
    client.post('/api/settings', json={'auto_rearm_after_s': 10})
    assert 5 < client.get('/api/status').json()['auto_rearm_in_s'] <= 10
    client.post('/api/settings', json={'auto_rearm_enabled': False})
    assert client.get('/api/status').json()['auto_rearm_in_s'] is None
    assert server.state.value == 'completed'
