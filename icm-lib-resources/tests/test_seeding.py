"""ResourceData seeds its assembler from the platform driver's ``last``: values published before the subscription
existed (poll-once scale factors, static ratings) are not lost, and a field still missing is asked for again."""
import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

import pytest

from icm.resources import resource as resource_module
from icm.resources import DeliveryPolicy, ResourceData
from icm.resources.resource import NOT_READ_AGAIN, DriverSeeder, driver_last

NOW = datetime.now(timezone.utc).isoformat()

# A resource composed of two devices: the inverter's frequency (scaled by a poll-once SunSpec scale factor) and the
# meter's power. The inverter publishes pushes on /multi only; the meter publishes polls on /all.
COMPOSED = {'kind': 'alias', 'uai': ['site', 'der', 'eng'], 'data_format': 'device', 'target_format': 'eng',
            'publication_topics': ['devices/site/pv/multi', 'devices/site/meter/all'],
            'transform': [{'#': 'transform(device_values())',
                           'Hz': "transform[Hz](scale_reg_pow_10('/Hz_SF'))", 'W': 'transform[W]()'}]}


def _entry(value, data_source='short_poll', updated=NOW):
    return {'value': value, 'updated': updated, 'data_source': data_source}


class FakeAgent:
    """vip.pubsub that captures handlers, and vip.rpc that answers the driver's ``last`` from ``devices``: a device
    topic to its points as ``last`` reports them, or an exception to raise. Every call is recorded."""

    def __init__(self, devices=None):
        self.devices = devices or {}
        self.handlers = {}
        self.calls = []
        self.vip = mock.MagicMock()
        self.vip.pubsub.subscribe.side_effect = self._subscribe
        self.vip.pubsub.unsubscribe.side_effect = lambda peer, prefix, callback: self.handlers.pop(prefix, None)
        self.vip.rpc.call.side_effect = self._call

    def _subscribe(self, peer, prefix, callback):
        self.handlers[prefix] = callback
        return mock.MagicMock(get=lambda: prefix)

    def _call(self, peer, method, topics, **kwargs):
        self.calls.append((peer, method, topics, kwargs))
        answer = self.devices.get(topics, {})
        if callable(answer):
            answer = answer(kwargs)

        def get(timeout=None):
            if isinstance(answer, Exception):
                raise answer
            return answer
        return SimpleNamespace(get=get)

    def publish(self, topic, values):
        self.handlers[topic]('pubsub', 'platform.driver', 'bus', topic, {}, [values, {}])


@pytest.fixture(autouse=True)
def inline_and_clock(monkeypatch):
    """Run seeds inline instead of on a greenlet, and give the back-off a clock the test moves."""
    clock = {'now': 1000.0}
    monkeypatch.setattr(resource_module, '_spawn', lambda fn: fn())
    monkeypatch.setattr(resource_module, 'time', SimpleNamespace(monotonic=lambda: clock['now'], time=time.time))
    return clock


def _subscribe(agent, policy='merge', definition=COMPOSED, **kwargs):
    out = []
    rd = ResourceData.from_definition(agent, 'site/der/eng', definition)
    rd.subscribe(lambda peer, sender, bus, topic, headers, message: out.append((headers, message)), {'kind': policy}, **kwargs)
    return rd, out


def _driver():
    return {'devices/site/pv': {'site/pv/Hz': _entry(5990), 'site/pv/Hz_SF': _entry(-2, 'poll_once'),
                                'site/pv/Other': _entry(1)},
            'devices/site/meter': {'site/meter/W': _entry(1200)}}


def test_the_chain_s_registers_are_required_and_are_context():
    rd = ResourceData.from_definition(FakeAgent(), 'site/der/eng', COMPOSED)
    assert rd.required_fields == {'Hz', 'Hz_SF', 'W'} and rd.context_fields == {'Hz_SF'}
    assert rd.device_topics() == ['devices/site/pv', 'devices/site/meter']


def test_a_merge_subscription_is_seeded_from_every_device():
    agent = FakeAgent(_driver())
    rd, out = _subscribe(agent)
    assert [(c[0], c[1], c[2]) for c in agent.calls] == [('platform.driver', 'last', 'devices/site/pv'),
                                                          ('platform.driver', 'last', 'devices/site/meter')]
    assert all(c[3] == {'data_source': True} for c in agent.calls)
    agent.publish('devices/site/pv/multi', {'Hz': 6000})        # the scale factor never arrives on the bus
    headers, message = out[-1]
    assert message == {'Hz': 60.0, 'W': 1200}
    assert headers[ResourceData.ASSEMBLY_HEADER]['merged'] == ['Hz_SF', 'W']
    assert rd._assembler._persistent == {'Hz_SF'}                # poll_once: it will not be read again
    assert len(agent.calls) == 2                                  # nothing missing: no further asks


def test_a_seed_retries_with_back_off_until_the_driver_answers(inline_and_clock, caplog):
    clock = inline_and_clock
    agent = FakeAgent({'devices/site/pv': RuntimeError('no such peer'), 'devices/site/meter': RuntimeError('no such peer')})
    with caplog.at_level(logging.DEBUG, logger='icm.resources.resource'):
        rd, out = _subscribe(agent)
        assert len(agent.calls) == 2
        agent.publish('devices/site/pv/multi', {'Hz': 6000})
        assert out[-1][1] == {'Hz': 6000} and len(agent.calls) == 2   # unscaled, and no ask inside the back-off
        clock['now'] += 1.0
        agent.publish('devices/site/pv/multi', {'Hz': 6000})
        assert len(agent.calls) == 4                              # asked again after 1 s, failed again: next wait 2 s
        clock['now'] += 1.5
        agent.publish('devices/site/pv/multi', {'Hz': 6000})
        assert len(agent.calls) == 4
        agent.devices = _driver()
        clock['now'] += 0.5
        agent.publish('devices/site/pv/multi', {'Hz': 6000})      # this ask succeeds; the next emit is complete
        agent.publish('devices/site/pv/multi', {'Hz': 6000})
    assert out[-1][1] == {'Hz': 60.0, 'W': 1200}
    assert len(agent.calls) == 6 and rd.seeder._retry == DriverSeeder.RETRY_MIN
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and 'not available' in warnings[0].getMessage()   # warned once, then quietly


def test_the_back_off_is_capped(inline_and_clock):
    clock = inline_and_clock
    agent = FakeAgent({'devices/site/pv': RuntimeError('down'), 'devices/site/meter': RuntimeError('down')})
    rd, out = _subscribe(agent)
    for _ in range(12):
        clock['now'] += rd.seeder._retry
        agent.publish('devices/site/pv/multi', {'Hz': 6000})
    assert rd.seeder._retry == DriverSeeder.RETRY_MAX


def test_a_point_the_driver_has_not_read_yet_is_asked_for_again(inline_and_clock):
    clock = inline_and_clock
    driver = _driver()
    driver['devices/site/pv']['site/pv/Hz_SF'] = _entry(None, 'poll_once', updated=None)   # the first poll is still due
    agent = FakeAgent(driver)
    rd, out = _subscribe(agent)
    agent.publish('devices/site/pv/multi', {'Hz': 6000})
    assert out[-1][1] == {'Hz': 6000, 'W': 1200}
    driver['devices/site/pv']['site/pv/Hz_SF'] = _entry(-2, 'poll_once')
    clock['now'] += 1.0
    agent.publish('devices/site/pv/multi', {'Hz': 6000})      # asks again: now read
    agent.publish('devices/site/pv/multi', {'Hz': 6000})
    assert out[-1][1] == {'Hz': 60.0, 'W': 1200}


def test_fields_no_device_has_are_not_asked_for_again(inline_and_clock, caplog):
    clock = inline_and_clock
    driver = _driver()
    del driver['devices/site/pv']['site/pv/Hz_SF']                # the inverter does not implement the scale factor
    agent = FakeAgent(driver)
    with caplog.at_level(logging.INFO, logger='icm.resources.resource'):
        rd, out = _subscribe(agent)
    assert any("site/der/eng: no device has ['Hz_SF']" in r.getMessage() for r in caplog.records)
    for _ in range(3):
        clock['now'] += 100.0
        agent.publish('devices/site/pv/multi', {'Hz': 6000})
    assert len(agent.calls) == 2 and out[-1][1] == {'Hz': 6000, 'W': 1200}


def test_a_driver_without_the_data_source_option_still_seeds():
    def old_driver(points):
        def answer(kwargs):
            if 'data_source' in kwargs:
                return RuntimeError("last() got an unexpected keyword argument 'data_source'")
            return {topic: {'value': e['value'], 'updated': e['updated']} for topic, e in points.items()}
        return answer
    agent = FakeAgent({device: old_driver(points) for device, points in _driver().items()})
    rd, out = _subscribe(agent)
    agent.publish('devices/site/pv/multi', {'Hz': 6000})
    assert out[-1][1] == {'Hz': 60.0, 'W': 1200}
    assert rd._assembler._persistent == set()                     # no data source reported: nothing marked persistent


def test_complete_does_not_wait_for_a_poll_once_field():
    definition = {**COMPOSED, 'transform': [{'#': 'transform(device_values())', 'Hz': 'transform[Hz]()',
                                             'WMax': 'transform[WMax]()', 'W': 'transform[W]()'}]}
    driver = {'devices/site/pv': {'site/pv/WMax': _entry(5000, 'static')}, 'devices/site/meter': {}}
    agent = FakeAgent(driver)
    rd, out = _subscribe(agent, 'complete', definition)
    agent.publish('devices/site/pv/multi', {'Hz': 60})
    assert out == []
    agent.publish('devices/site/meter/all', {'W': 1200})
    assert out[-1][1] == {'Hz': 60, 'WMax': 5000, 'W': 1200}


def test_seeding_is_off_without_a_policy_or_a_driver():
    agent = FakeAgent(_driver())
    _subscribe(agent, policy='each')
    _subscribe(agent, driver=None)
    assert agent.calls == []


def test_a_seed_that_finishes_after_unsubscribe_is_dropped(monkeypatch):
    pending = []
    monkeypatch.setattr(resource_module, '_spawn', pending.append)
    agent = FakeAgent(_driver())
    rd, out = _subscribe(agent)
    rd.unsubscribe()
    pending.pop()()                                                # the seed runs late: nothing to seed, no error
    assert agent.calls == [] and rd._assembler is None


def test_reload_with_a_new_field_asks_for_it():
    agent = FakeAgent(_driver())
    definition = {**COMPOSED, 'publication_topics': ['devices/site/pv/multi'],
                  'transform': [{'#': 'transform(device_values())', 'Hz': 'transform[Hz]()'}]}
    rd, out = _subscribe(agent, definition=definition)
    assert len(agent.calls) == 1
    rd.reload({**definition, 'transform': [{'#': 'transform(device_values())', 'Hz': 'transform[Hz]()',
                                            'Other': 'transform[Other]()'}]})
    assert len(agent.calls) == 2 and rd._assembler.known()['Other'] == 1


def test_driver_last_reports_values_times_sources_and_unread_points():
    agent = FakeAgent({'devices/d': {'d/a': _entry(3, 'poll_once', '2026-12-08T12:00:00+00:00'),
                                     'd/b': {'value': None, 'updated': None}}})
    reported = driver_last(agent, 'platform.driver', 'devices/d', timeout=2, data_source=True)
    assert reported['d/a'] == (3, datetime(2026, 12, 8, 12, tzinfo=timezone.utc).timestamp(), 'poll_once', True)
    assert reported['d/b'].read is False
    assert agent.calls == [('platform.driver', 'last', 'devices/d', {'data_source': True})]
    assert NOT_READ_AGAIN == {'poll_once', 'static', 'never', 'never_poll'}


def test_a_seeder_for_every_point_grows_the_required_set():
    """A device bridge's merge keeps every point it has seen: seeding all points of the device does the same."""
    from icm.resources import Assembler
    agent = FakeAgent(_driver())
    assembler = Assembler(DeliveryPolicy(kind='merge'))
    seeder = DriverSeeder(agent, 'platform.driver', lambda: ['devices/site/pv'], lambda: assembler, grow_required=True)
    assert seeder.seed() == frozenset()
    assert assembler.required == {'Hz', 'Hz_SF', 'Other'} and assembler._persistent == {'Hz_SF'}
    assert assembler.offer({'Hz': 6000}).values == {'Hz': 6000, 'Hz_SF': -2, 'Other': 1}


def test_a_seeder_for_every_point_retries_after_a_failure(inline_and_clock):
    from icm.resources import Assembler
    clock = inline_and_clock
    agent = FakeAgent({'devices/site/pv': RuntimeError('down')})
    assembler = Assembler(DeliveryPolicy(kind='merge'))
    seeder = DriverSeeder(agent, 'platform.driver', lambda: ['devices/site/pv'], lambda: assembler, grow_required=True)
    seeder.request()
    seeder.request()                                             # inside the back-off: not asked
    assert len(agent.calls) == 1
    agent.devices = _driver()
    clock['now'] += 1.0
    seeder.request()
    assert len(agent.calls) == 2 and assembler.known(every=True)['Hz_SF'] == -2


def test_a_seeder_runs_requests_with_the_spawn_it_is_given():
    from icm.resources import Assembler
    spawned = []
    agent = FakeAgent(_driver())
    assembler = Assembler(DeliveryPolicy(kind='merge'))
    seeder = DriverSeeder(agent, 'platform.driver', lambda: ['devices/site/pv'], lambda: assembler, spawn=spawned.append)
    seeder.request()
    assert len(spawned) == 1 and agent.calls == []
    spawned[0]()
    assert len(agent.calls) == 1 and assembler.known(every=True)['Hz_SF'] == -2


def test_a_later_stage_s_registers_are_traced_back_to_the_device_fields():
    """A register read in a later stage (a SunSpec model's 702.VNom) is required as the device point it comes from,
    not as the first segment of its path; one no stage produces (DECP.HzNom) is not asked of the driver at all."""
    definition = {**COMPOSED, 'publication_topics': ['devices/site/pv/multi'], 'transform': [
        {'#': 'transform(device_values())', '701': {'Hz': 'transform[Hz]()'}, '702': {'VNom': 'transform[VNom]()'}},
        {'Pct': "transform[701, Hz](scale_reg('/702.VNom'))", 'Nom': "transform[701, Hz](scale_reg('/DECP.HzNom'))"}]}
    rd = ResourceData.from_definition(FakeAgent(), 'site/der/eng', definition)
    assert rd.required_fields == {'Hz', 'VNom'} and rd.context_fields == {'VNom'}
