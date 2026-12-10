import logging
import time

from datetime import datetime, timezone
from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Callable, Iterable, NamedTuple

from .codecs import decoder_for, encoder_for
from icm.transforms.parser import TransformParser

from .definitions import DeliveryPolicy, LocalAlias, LocalCanonical, parse_definition

try:
    from volttron.utils.jsonrpc import RemoteError
except ImportError:  # pragma: no cover - the parser and models are usable without a VOLTTRON client.
    class RemoteError(Exception):
        """Stand-in so ResourceData.lookup can be imported without VOLTTRON; never raised."""
        exc_info: dict = {}

_log = logging.getLogger(__name__)


def _is_transform_not_found(error: RemoteError) -> bool:
    """Whether a RemoteError from the presentation service reports a TransformNotFoundError."""
    exc_info = getattr(error, 'exc_info', None) or {}
    return 'TransformNotFoundError' in str(exc_info.get('exc_type', '')) or 'TransformNotFoundError' in str(error)


#: The key under which a device-format message carries ordered write batches (curve writes); see the service's
#: ``dnp3_device_transforms``. Each batch is a flat ``{point: value}`` mapping whose key order is the write order.
SEQUENCE = 'sequence'

ALL, MULTI = 'all', 'multi'


def publication_topics(topic: str) -> list[str]:
    """The topics a canonical resource's values arrive on: its publication topic and, when that is a device's
    ``/all`` topic, the device's ``/multi`` topic too (pushed values are published there)."""
    topic = str(topic).rstrip('/')
    if topic.endswith(f'/{ALL}'):
        return [topic, topic[:-len(ALL)] + MULTI]
    return [topic]


def message_values(message) -> dict | None:
    """The point values of a device publication: ``[values, meta]`` (the platform driver) or a bare ``{point: value}``."""
    if isinstance(message, (list, tuple)) and message and isinstance(message[0], dict):
        return dict(message[0])
    if isinstance(message, dict):
        return dict(message)
    return None


def same_value(a, b) -> bool:
    """Equality as a device would see it: exact, or within a relative 1e-9 for numbers (not booleans)."""
    if a == b:
        return True
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))
    return False


def _epoch(stamp) -> float | None:
    """Seconds since the epoch for an ISO 8601 string as the driver's ``last`` RPC reports (naive means UTC)."""
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()

#: Data Sources (the platform driver's registry column) whose points are not read again after their first value: a
#: value seeded from the driver for one of them stays valid. ``never`` is the name before base-driver 2.0.0rc8.
NOT_READ_AGAIN = frozenset({'poll_once', 'static', 'never', 'never_poll'})


class LastValue(NamedTuple):
    """One point as the platform driver's ``last`` reports it."""
    value: Any
    updated: float | None           #: seconds since the epoch, None when the driver has no time for it
    data_source: str | None         #: the point's Data Source, when asked for and reported
    read: bool                      #: whether the driver has a value at all (a point never read has neither)


def driver_last(agent, driver: str, topics: str | list[str], *, timeout: float | None = None,
                data_source: bool = False) -> dict[str, LastValue]:
    """The platform driver's ``last`` for ``topics`` (points, or a device topic for all its points), by point topic.
    ``data_source`` asks for each point's Data Source; a driver too old to know the option is asked again without it.
    Raises what the call raises."""
    def ask(**kwargs):
        pending = agent.vip.rpc.call(driver, 'last', topics, **kwargs)
        return pending.get(timeout=timeout) if timeout else pending.get()

    try:
        reported = ask(data_source=True) if data_source else ask()
    except Exception as e:
        if not (data_source and 'data_source' in str(e)):
            raise
        _log.debug(f'{driver} does not report data sources; asking for last values without them.')
        reported = ask()
    result = {}
    for topic, entry in (reported or {}).items():
        if isinstance(entry, dict):
            value, updated, source = entry.get('value'), entry.get('updated'), entry.get('data_source')
        else:
            value, updated, source = entry, None, None
        result[str(topic).rstrip('/')] = LastValue(value, _epoch(updated), source, not (value is None and not updated))
    return result


def device_topic(publication_topic: str) -> str | None:
    """The device topic behind a device's publication topic (its ``/all`` or ``/multi`` topic), as the driver's
    ``last`` takes it; None for a topic that is not a device's publications."""
    base, _, suffix = str(publication_topic).rstrip('/').rpartition('/')
    return base if suffix in (ALL, MULTI) and base else None


def _spawn(fn: Callable) -> None:
    """Run ``fn`` off the caller's greenlet (a subscription callback must not wait on an RPC)."""
    try:
        import gevent
        gevent.spawn(fn)
    except ImportError:                                             # pragma: no cover - the agents always have gevent
        import threading
        threading.Thread(target=fn, daemon=True).start()


class DriverSeeder:
    """Seeds an :class:`~icm.resources.assembler.Assembler` from the platform driver's ``last``, so values published
    before a subscription existed (a ``poll_once`` scale factor, a ``static`` rating) are not lost.

    ``devices`` gives the device topics to ask (see :func:`device_topic`) and ``assembler`` the assembler currently in
    use (None when there is none); both are called at each seed, so they may change. :meth:`request` asks off the
    caller's greenlet (with ``spawn``, an agent's ``core.spawn``, when given) for the given fields, or for every point of the devices with ``fields=None``. A request is
    ignored while one is under way or while the back-off runs: after a seed that failed or left asked-for fields
    missing, the next is allowed after ``RETRY_MIN`` seconds, doubling to ``RETRY_MAX``. Fields none of the devices has
    are not asked for again until :meth:`reset`. Points whose Data Source is in ``NOT_READ_AGAIN`` are seeded as
    persistent. With ``grow_required``, every point seeded joins the assembler's required set (a device bridge's
    merge, which keeps every point it has seen).
    """
    TIMEOUT = 10.0
    RETRY_MIN = 1.0
    RETRY_MAX = 60.0

    def __init__(self, agent, driver: str, devices: Callable[[], Iterable[str]], assembler: Callable[[], Any], *,
                 label: str = '', grow_required: bool = False, spawn: Callable[[Callable], Any] | None = None):
        self.agent, self.driver, self.devices, self.assembler = agent, driver, devices, assembler
        self.label = label or driver
        self.grow_required = grow_required
        self.spawn = spawn                       # how a request runs off the caller (an agent's core.spawn); gevent by default
        self.absent: set[str] = set()            # asked-for fields no device has
        self._running = False
        self._retry = self.RETRY_MIN
        self._not_before = 0.0                   # time.monotonic() before which no seed is asked for
        self._failed = False                     # whether the last ask failed (warn once, then debug)

    def reset(self) -> None:
        """Forget the back-off and the fields known to be absent (after a reload, or a new subscription)."""
        self.absent.clear()
        self._retry, self._not_before, self._failed = self.RETRY_MIN, 0.0, False

    def _wanted(self, fields: Iterable[str] | None) -> frozenset[str] | None:
        return None if fields is None else frozenset(fields) - self.absent

    def request(self, fields: Iterable[str] | None = None) -> None:
        """Seed ``fields`` (every point of the devices when None) soon, unless asking now would be too early."""
        if self._running or time.monotonic() < self._not_before or self.assembler() is None:
            return
        wanted = self._wanted(fields)
        if wanted is not None and not wanted:
            return
        self._running = True
        (self.spawn or _spawn)(lambda: self._run(wanted))

    def _run(self, wanted) -> None:
        try:
            self.seed(wanted)
        finally:
            self._running = False

    def seed(self, fields: Iterable[str] | None = None) -> frozenset[str]:
        """Ask the driver now and seed the assembler with what it reports. Returns the asked-for fields still missing
        (none known-absent among them; always empty for ``fields=None`` unless the ask failed)."""
        assembler = self.assembler()
        wanted = self._wanted(fields)
        if assembler is None or (wanted is not None and not wanted):
            return frozenset()
        reported: dict[str, LastValue] = {}
        failed = None
        for device in self.devices():
            try:
                points = driver_last(self.agent, self.driver, device, timeout=self.TIMEOUT, data_source=True)
            except Exception as e:
                failed = e
                continue
            for topic, last in points.items():
                point = topic.rsplit('/', 1)[-1]
                if (wanted is None or point in wanted) and (point not in reported or not reported[point].read):
                    reported[point] = last
        if self.assembler() is not assembler:
            return frozenset()                                     # unsubscribed or re-subscribed meanwhile
        read = {p: last for p, last in reported.items() if last.read}
        now_mono, now_epoch = assembler.clock(), time.time()
        assembler.seed({p: last.value for p, last in read.items()},
                       {p: now_mono - max(0.0, now_epoch - last.updated) if last.updated is not None else now_mono
                        for p, last in read.items()},
                       persistent=[p for p, last in read.items() if last.data_source in NOT_READ_AGAIN])
        if self.grow_required and read:
            assembler.required = assembler.required | frozenset(read)
        if failed is None and wanted is not None:
            newly_absent = wanted - set(reported)
            if newly_absent:
                _log.info(f'{self.label}: no device has {sorted(newly_absent)}; not asking for them again.')
            self.absent |= newly_absent
        if wanted is None:
            still = frozenset() if failed is None else frozenset({'*'})
        else:
            still = (assembler.missing() & wanted) - self.absent
        if failed is not None or still:
            if failed is not None:
                level = logging.DEBUG if self._failed else logging.WARNING
                _log.log(level, f'{self.label}: last values from {self.driver} not available ({failed!r}); '
                                f'asking again in {self._retry:g} s.')
            self._failed = failed is not None
            self._not_before = time.monotonic() + self._retry
            self._retry = min(self._retry * 2, self.RETRY_MAX)
        else:
            self._failed, self._retry, self._not_before = False, self.RETRY_MIN, 0.0
        return frozenset() if wanted is None else still


class Resource(BaseModel):
    model_config = ConfigDict(validate_assignment=True, populate_by_name=True)
    data_format: str
    owner: str
    #: Wire encoding of the resource's messages: ``json`` (the default when unset) or ``protobuf``. For an alias it
    #: is the encoding its remote topic carries; the format declaration names the protobuf message (``proto``).
    encoding: str | None = None
    #: The edition of the wire format's standard the remote speaks, when the codec depends on it: the OpenFMB release
    #: (``'2.1'``, ``'2.2'``) whose protobuf descriptors encode and decode this alias. Unset means the newest known.
    edition: str | None = None
    #: Per-resource values transform expressions reach with ``param('name')``, e.g. ``{"mrid": "..."}`` for the
    #: device mRID an OpenFMB header carries. An alias's parameters are merged over the canonical resource's.
    parameters: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def create(cls, resource_config):
        try:
            match resource_config['resource_type'].lower():
                case 'canon' | 'canonical':
                    return CanonicalResource(**resource_config['resource'])
                case 'alias' | 'aliased':
                    return AliasedResource(**resource_config['resource'])
                case _:
                    raise TypeError(f"Resource type {resource_config['resource_type']} is not supported")
        except KeyError:
            raise TypeError(f"Malformed resource definition {resource_config['resource']}.")

class CanonicalResource(Resource):
    model_config = ConfigDict(validate_assignment=True, populate_by_name=True)
    publication_topic: str | None = None
    rpc_topic: str | None = None


class AliasedResource(Resource):
    model_config = ConfigDict(validate_assignment=True, populate_by_name=True)
    references: tuple

class ResourceData:
    """A resource as one consumer sees it: the canonical publications it subscribes to, the chain that turns them
    into the wanted format and the codec that puts them on the wire.

    Two constructors: :meth:`lookup` resolves a UAI through the presentation service, :meth:`from_definition` takes a
    definition from the agent's own configuration. Both produce the same object; ``origin`` says which
    (``'resolved'`` or ``'local'``). :meth:`reload` re-resolves or re-reads and recompiles. :meth:`subscribe` takes an
    optional :class:`~icm.resources.definitions.DeliveryPolicy`; without one every arrival is delivered as it comes.

    With a policy, the assembler is seeded from the platform driver's ``last`` for every device the resource reads
    (see :class:`DriverSeeder`), so values published before the subscription are not lost. A required field still
    missing afterwards (the driver was not up, or had not read the point yet) is asked for again when an arrival or the
    clock finds it missing, with a back-off. A field none of the devices has is not asked for again until the resource
    is reloaded or subscribed anew.
    """
    SERVICE = 'platform.presentation'
    ASSEMBLY_HEADER = 'icm-assembly'
    ORIGIN_HEADER = 'icm-origin'
    DRIVER = 'platform.driver'

    def __init__(self, agent, local_topic, resource_def, *, origin: str = 'resolved', definition=None, lookup_args: tuple | None = None):
        self.agent = agent
        self.local_topic = local_topic
        self.origin = origin
        self.definition = definition
        self._lookup_args = lookup_args
        self._callback = None
        self._policy: DeliveryPolicy | None = None
        self._assembler = None
        self._subscriptions: list[tuple[str, Callable]] = []
        self._ticker = None
        self.seeder: DriverSeeder | None = None
        self._compile(resource_def)

    def _compile(self, resource_def: dict) -> None:
        """Freeze a resolved dict into the chain, the codec and the field set the chain reads."""
        self.resource_def = resource_def
        # No 'transform' (resolved without a target format) or an empty chain means the resource is already
        # in the wanted format; both compile to the identity. The resource's parameters bind param() expressions.
        parser = TransformParser(context=self.resource_def.get('parameters') or {})
        chain = self.resource_def.get('transform') or []
        self.transform = parser.build_transform_from_schema(chain)
        write_chain = self.resource_def.get('write_transform')
        self.write_transform = parser.build_transform_from_schema(write_chain) if write_chain is not None else None
        # The fields the chain reads, as a device publishes them: the first segment of each source path, and the
        # fields the registers its expressions read come from (a SunSpec scale factor, a nameplate rating, traced
        # back from a later stage to the device field that feeds it). The latter are also the context fields:
        # merged and seeded, but not waited for by a 'complete' policy.
        fields = {str(src[0]) for src in parser.field_map(chain).sources() if src and str(src[0]) != '#'} if chain else set()
        references = parser.source_references(chain) if chain else set()
        self.context_fields: frozenset[str] = frozenset(references - fields)
        self.required_fields: frozenset[str] = frozenset(fields | references)
        # The wire codec of the target format (``codec`` from resolve): identity for JSON, else e.g. protobuf.
        codec = self.resource_def.get('codec')
        self.encode: Callable[[Any], Any] = encoder_for(codec)
        self.decode: Callable[[Any], Any] = decoder_for(codec)

    # ---- constructors -----------------------------------------------------------------------------------------------
    @classmethod
    def lookup(cls, agent, local_topic: tuple | list | str, delimiter='/', strict: bool = False):
        """The resource behind ``local_topic``, resolved through the presentation service. ``strict`` requires the
        UAI to name a resource exactly; without it the service falls back to the longest registered prefix, which
        suits point-level lookups but not deciding where a message that arrived on a topic belongs."""
        if isinstance(local_topic, list):
            uai = tuple(local_topic)
        elif isinstance(local_topic, str):
            uai = local_topic.split(delimiter)
        elif not isinstance(local_topic, tuple):
            _log.warning(f'Invalid topic received: {local_topic}')
            return None
        else:
            uai = local_topic
        resource_def = cls._resolve(agent, uai, strict, local_topic)
        if resource_def is None:
            return None
        return cls(agent, local_topic, resource_def, origin='resolved', lookup_args=(uai, strict)) if resource_def else None

    @classmethod
    def _resolve(cls, agent, uai, strict: bool, local_topic) -> dict | None:
        try:
            resource_def = agent.vip.rpc.call(cls.SERVICE, 'resolve', uai, strict=strict).get()
        except RemoteError as e:
            if not _is_transform_not_found(e):
                raise
            # The topic resolves to a resource, but nothing can convert it into the format the alias asks
            # for. Treat it like an unknown resource so the caller drops the message with a warning.
            _log.warning(f'Resource {local_topic} cannot be provided in the requested format: {e.message}')
            return None
        _log.debug(f'@@@@@@@@ RESOURCE DEF: {resource_def}')
        return resource_def

    @classmethod
    def from_definition(cls, agent, local_topic, definition: dict | LocalCanonical | LocalAlias):
        """A resource from the agent's own configuration (a :class:`LocalCanonical` or :class:`LocalAlias`, or the
        dict form of one): no service is involved, the chain is run as declared, and the UAI must match exactly."""
        parsed = parse_definition(definition)
        return cls(agent, local_topic, parsed.as_resolved(), origin='local', definition=parsed)

    def reload(self, definition: dict | LocalCanonical | LocalAlias | None = None) -> bool:
        """Re-resolve (a resolved resource) or re-read the definition (a local one; a new ``definition`` replaces the
        old) and recompile. An active subscription follows: when the publication topics changed it is moved.
        Returns False when a resolved resource no longer resolves; the old chain then stays in force."""
        if self.origin == 'local':
            if definition is not None:
                self.definition = parse_definition(definition)
            resource_def = self.definition.as_resolved()
        else:
            if definition is not None:
                raise ValueError('a resolved resource reloads from the service; a definition belongs to from_definition.')
            uai, strict = self._lookup_args
            resource_def = self._resolve(self.agent, uai, strict, self.local_topic)
            if not resource_def:
                return False
        before = self.publication_topics()
        self._compile(resource_def)
        if self._callback is not None and self.publication_topics() != before:
            callback, policy = self._callback, self._policy
            self.unsubscribe()
            self.subscribe(callback, policy)
        elif self._assembler is not None:
            self._assembler.required = self.required_fields
            self._assembler.context = self.context_fields
            if self.seeder is not None:
                self.seeder.reset()
            self._request_seed()
        return True

    # ---- subscription -----------------------------------------------------------------------------------------------
    def publication_topics(self) -> list[str]:
        """The topics a canonical resource's values arrive on: its publication topic and, when that is a device's
        ``/all`` topic, the device's ``/multi`` topic too (pushed values are published there); for a composed
        resource, every declared publication topic."""
        declared = self.resource_def.get('publication_topics')
        if declared:
            topics: list[str] = []
            for topic in declared:
                topics += [t for t in publication_topics(topic) if t not in topics]
            return topics
        return publication_topics(self.resource_def['publication_topic'])

    def subscribe(self, callback: Callable, policy: DeliveryPolicy | dict | None = None, *, driver: str | None = DRIVER):
        """Subscribe to the canonical resource's publications and hand ``callback`` each delivery, transformed and
        encoded, under this resource's local topic. Without ``policy`` every publication is delivered as it arrives;
        with one, the :class:`~icm.resources.assembler.Assembler` decides when and with which fields, and the headers
        carry the assembly record (``icm-assembly``) and the definition's origin (``icm-origin``). With a policy the
        assembler is seeded from ``driver``'s ``last`` (see the class); ``driver=None`` turns seeding off."""
        from .assembler import Assembler, Ticker
        self._callback = callback
        self._policy = DeliveryPolicy(**policy) if isinstance(policy, dict) else policy
        self._assembler = (Assembler(self._policy, self.required_fields, context=self.context_fields)
                           if self._policy and self._policy.kind != 'each' else None)
        self.seeder = (DriverSeeder(self.agent, driver, self.device_topics, lambda: self._assembler, label=str(self.local_topic))
                       if driver and self._assembler is not None else None)

        def deliver(peer, sender, bus, headers, payload, emit=None):
            if emit is not None:
                headers = {**(headers or {}), self.ASSEMBLY_HEADER: emit.as_header(), self.ORIGIN_HEADER: self.origin}
                if emit.missing:
                    self._request_seed()
            callback(peer, sender, bus, self.local_topic, headers, self.encode(self.transform.execute(payload)))

        def handle_incoming(peer, sender, bus, topic, headers, message):
            _log.debug(f'@@@@@ CANONICAL MESSAGE ({topic}): {message}')
            if self._assembler is None:
                deliver(peer, sender, bus, headers, message)
                return
            emit = self._assembler.offer(message)
            if emit is not None:
                deliver(peer, sender, bus, headers, emit.values, emit)
            else:
                self._request_seed()            # e.g. a 'complete' waiting for a field that will not arrive again
            self._arm_ticker(lambda e: deliver(peer, sender, bus, headers, e.values, e))

        results = []
        for topic in self.publication_topics():
            results.append(self.agent.vip.pubsub.subscribe(peer='pubsub', prefix=topic, callback=handle_incoming).get())
            self._subscriptions.append((topic, handle_incoming))
        if self._assembler is not None and self._policy.kind == 'interval':
            self._arm_ticker(lambda e: deliver('pubsub', None, None, {}, e.values, e))
        self._request_seed()
        return results[0] if results else None

    def unsubscribe(self) -> None:
        """Drop the subscriptions and any pending timer."""
        for topic, handler in self._subscriptions:
            try:
                self.agent.vip.pubsub.unsubscribe(peer='pubsub', prefix=topic, callback=handler)
            except Exception as e:                     # the bus may already be gone
                _log.debug(f'unsubscribe {topic}: {e}')
        self._subscriptions.clear()
        if self._ticker is not None:
            self._ticker.cancel()
            self._ticker = None
        self._callback = None
        self._assembler = None                 # a seed still under way finds nothing to seed

    def _arm_ticker(self, on_due: Callable) -> None:
        """Run ``due`` when the assembler says the clock matters (a ``max_wait`` or an ``interval``)."""
        from .assembler import Ticker
        assembler = self._assembler
        if assembler is None or assembler.next_due() is None or self._ticker is not None:
            return
        self._ticker = Ticker(assembler, on_due)
        self._ticker.start()

    # ---- seeding from the driver ------------------------------------------------------------------------------------
    def device_topics(self) -> list[str]:
        """The device topics the resource's values come from, as the driver's ``last`` takes them: each publication
        topic less its ``/all`` or ``/multi`` suffix. Topics that are not a device's publications are left out."""
        devices: list[str] = []
        for topic in self.publication_topics():
            device = device_topic(topic)
            if device and device not in devices:
                devices.append(device)
        return devices

    def _request_seed(self) -> None:
        """Ask the driver for the required fields still missing (see :class:`DriverSeeder` for when it does)."""
        if self.seeder is not None and self._assembler is not None:
            self.seeder.request(self._assembler.missing())

    def seed(self) -> frozenset[str]:
        """Ask the driver now for the required fields still missing; returns those still missing afterwards."""
        if self.seeder is None or self._assembler is None:
            return frozenset()
        return self.seeder.seed(self._assembler.missing())


class ResourceWriter:
    """The points an agent means a canonical resource (a device) to hold, against what the device last reported.

    A bridge, or any other writer, asks ``select`` which of a message's points need writing: a point is written unless
    the device's last known value equals it. Knowledge of the device comes from three places, the newest winning: the
    device's own publications (``subscribe``, or ``observe`` for a caller that already receives them); this writer's
    successful writes (``record``), held as provisional knowledge until the device reports; and the platform driver's
    ``last`` RPC, asked for the points whose knowledge is missing or older than ``stale_after`` seconds (``None``, the
    default, never asks).

    Comparing with the device rather than with our own last write is what keeps a mirrored device from drifting: when
    another writer changes a point, the device's publication replaces the provisional knowledge, and the next message
    carrying the intended value writes it again. ``drifted`` lists such points for a caller that wants to re-assert
    without waiting for a message. Ordered ``sequence`` batches are always written; they are not point values.
    """

    def __init__(self, agent, rpc_topic: str, publication_topic: str | None = None, *, driver: str = 'platform.driver',
                 stale_after: float | None = None, rpc_timeout: float | None = None, clock: Callable[[], float] = time.time):
        self.agent = agent
        self.rpc_topic = str(rpc_topic).rstrip('/')
        self.publication_topic = publication_topic
        self.driver = driver
        self.stale_after = stale_after
        self.rpc_timeout = rpc_timeout
        self.clock = clock
        self.observed: dict[str, tuple[Any, float]] = {}      # point -> (value the device is known to hold, when known)
        self.intended: dict[str, Any] = {}                    # point -> value this writer last wrote successfully
        self._callbacks: list[tuple[str, Callable]] = []

    def subscribe(self) -> list[str]:
        """Follow the device's own publications (its ``/all`` polls and ``/multi`` pushes); returns the topics."""
        if not self.publication_topic or self._callbacks:
            return [t for t, _ in self._callbacks]

        def handle(peer, sender, bus, topic, headers, message):
            self.observe(message)

        for topic in publication_topics(self.publication_topic):
            self.agent.vip.pubsub.subscribe(peer='pubsub', prefix=topic, callback=handle)
            self._callbacks.append((topic, handle))
        return [t for t, _ in self._callbacks]

    def unsubscribe(self) -> None:
        for topic, handle in self._callbacks:
            try:
                self.agent.vip.pubsub.unsubscribe(peer='pubsub', prefix=topic, callback=handle)
            except Exception as e:                                                    # pragma: no cover
                _log.warning(f'{self.rpc_topic}: unable to unsubscribe from {topic}: {e!r}')
        self._callbacks.clear()

    def observe(self, message, when: float | None = None) -> None:
        """Take a publication of the device as its current values."""
        values = message_values(message)
        if values is None:
            return
        when = self.clock() if when is None else when
        for point, value in values.items():
            self.observed[point] = (value, when)

    def refresh(self, points: Iterable[str]) -> None:
        """Ask the driver what it last saw for ``points`` (its ``last`` RPC: value and update time per point topic).
        A point the driver has never seen stays unknown; a failed call is logged and leaves knowledge as it was."""
        points = [p for p in points if p != SEQUENCE]
        if not points:
            return
        topics = [f'{self.rpc_topic}/{point}' for point in points]
        try:
            reported = driver_last(self.agent, self.driver, topics, timeout=self.rpc_timeout)
        except Exception as e:
            _log.warning(f'{self.rpc_topic}: the driver did not report last values for {len(points)} point(s): {e!r}')
            return
        for topic, last in reported.items():
            if not last.read:
                continue                                                  # never read or written: still unknown
            point = topic.rsplit('/', 1)[-1]
            self.observed[point] = (last.value, self.clock() if last.updated is None else last.updated)

    def select(self, values: dict, *, force: bool = False) -> dict:
        """The subset of ``values`` worth writing: every point whose value the device is not known to hold already.
        ``force`` writes everything (a caller re-asserting on purpose). Points unknown or stale are refreshed from the
        driver first when ``stale_after`` is set."""
        if force:
            return dict(values)
        if self.stale_after is not None:
            now = self.clock()
            stale = [p for p in values if p != SEQUENCE
                     and (p not in self.observed or now - self.observed[p][1] > self.stale_after)]
            if stale:
                self.refresh(stale)
        return {p: v for p, v in values.items()
                if p == SEQUENCE or p not in self.observed or not same_value(self.observed[p][0], v)}

    def record(self, written: dict, when: float | None = None) -> None:
        """What was just written successfully: intended from now on, and provisionally what the device holds."""
        when = self.clock() if when is None else when
        for point, value in (written or {}).items():
            if point == SEQUENCE:
                continue
            self.intended[point] = value
            self.observed[point] = (value, when)

    def drifted(self) -> dict[str, tuple[Any, Any]]:
        """Points the device is known to hold at a value other than the one this writer last wrote:
        ``{point: (intended, observed)}``."""
        return {p: (v, self.observed[p][0]) for p, v in self.intended.items()
                if p in self.observed and not same_value(self.observed[p][0], v)}
