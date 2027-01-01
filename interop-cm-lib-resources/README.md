# interop-cm-lib-resources

Resources for interoperability agents: the models a resource is declared with, the clients that read and write one,
and the codecs that turn a transform's output into a wire payload.

- `icm.resources.resource`: `Resource`, `CanonicalResource` and `AliasedResource` (pydantic); `ResourceData`, which
  subscribes to a resource's publications and hands each one over transformed and encoded; `ResourceWriter`, which
  tracks what a target device is known to hold so a writer sends only what changed.
- `icm.resources.codecs`: `encoder_for` and `decoder_for` a codec declaration (`json`, or `protobuf` with an OpenFMB
  message name and edition).
- `icm.resources.openfmb.bus`: the headers OpenFMB messages travel with on the platform bus (content type, protobuf
  message name, origin, remote).
- `icm.resources.openfmb.descriptors`: the OpenFMB protobuf descriptors of each edition (1.0, 2.0, 2.1, 2.2), each in
  its own descriptor pool, so participants on different releases can be served from one process.

```python
from icm.resources import ResourceData

resource = ResourceData.lookup(agent, 'site/inverter/ess')     # resolved through the presentation service
resource.subscribe(lambda peer, sender, bus, topic, headers, message: ...)
```

A resource may also come from the agent's own configuration, with no service involved (`icm.resources.definitions`):
a `LocalCanonical` names where a device publishes and in which format, a `LocalAlias` adds the chain (the same stage
list the service's mapping files hold) and the codec. `ResourceData.from_definition(agent, topic, definition)` builds the
same object `lookup` does; `origin` says which constructor made it, and `reload()` re-resolves or re-reads and recompiles,
moving an active subscription when the publication topics change.

`subscribe` takes an optional `DeliveryPolicy` saying when a message is wanted out of several arrivals: `each` (every
arrival, the default), `complete` (once every field the chain reads has arrived, or after `max_wait`), `merge` (every
arrival merged over the last known values, `stale_after` dropping old ones), `interval` (every N seconds from the last
known values) or `trigger` (when a named field changes). The `Assembler` behind it is pure and clock-driven, and each
delivery's headers carry what was fresh, merged or missing (`icm-assembly`) and the definition's origin (`icm-origin`).

The fields a chain reads include the registers its expressions refer to, such as the scale factor in
`scale_reg_pow_10('/Hz_SF')`. These are context fields: they are merged and seeded like the rest, but `complete` does
not wait for them.

With a policy, the assembler is first seeded from the platform driver's `last`, for every device the resource is
published from (`subscribe(..., driver='platform.driver')`; `driver=None` turns this off). That recovers values
published before the subscription existed. A field whose Data Source is `poll_once`, `static` or `never_poll` is not
read again by the driver, so its seeded value never goes stale and counts as present for `complete`. A required field
still missing afterwards is asked for again when an arrival or the clock finds it missing. The retry backs off from 1 s
to 60 s, and fields no device of the resource has are not asked for again.

The seeding itself is `DriverSeeder`, usable by any agent that runs its own `Assembler` (the resource bridge does). It
asks the driver for given fields, or for every point of the devices, and with `grow_required` adds every point it seeds
to the assembler's required set.

An agent that runs its own `Assembler` puts an `AssembledDelivery` around it, as `ResourceData` does. Arrivals go to
`offer()`, and every emit, from an arrival or from the clock, goes to the agent's `deliver` callback. The clock is one
timer at the assembler's next deadline, set again after every arrival and emit, so each `complete` window gets its own
`max_wait` and each `interval` counts from the last emit. Fields still missing are asked of a `DriverSeeder` when one is
given, and `widen()` adds fields an agent learns it needs only after choosing a chain. The timer is gevent's
`spawn_later` by default; `later=` takes another with the same shape.

## OpenFMB descriptors and editions

`icm/resources/openfmb/generate_descriptors.py` reads the serialised file descriptors out of the OpenFMB
`psm-protobuf-python` bindings (a clone named by `OPENFMB_PSM_PROTOBUF_PYTHON`, with its tags fetched) at each release
tag (`v1.0.0` to `v2.2.0`) and stores one `FileDescriptorSet` per edition in `icm/resources/openfmb/descriptors/`. At
runtime `icm.resources.openfmb.descriptors` loads each into a private descriptor pool, because protobuf's shared
default pool refuses a second edition of the same `.proto` file.

`icm.resources.codecs.openfmb` turns a transform's output dict into protobuf bytes and back (`encode`, `decode`), keyed
by the message name a format declares as `proto` and by the edition the alias declares (unset means the newest).
Nothing on the wire names the edition, so the alias has to: a 2.1 participant's messages decode through the 2.1 pool
and a 2.2 participant's through the 2.2 pool, and both reach the same transforms, since shared messages keep their
field names across editions.

## Extras

- `openfmb`: the protobuf runtime, for encoding and decoding OpenFMB profiles.
- `volttron`: `volttron-core`, for `ResourceData` and `ResourceWriter`, which speak VIP pubsub and RPC. The models,
  codecs and headers need no platform.

Depends on `interop-cm-lib-transforms` and pydantic.
