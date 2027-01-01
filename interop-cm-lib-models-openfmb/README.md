# interop-cm-lib-models-openfmb

OpenFMB profile models as pydantic classes: `icm.models.openfmb`. The classes are generated from the OpenFMB `psm-protobuf-python` bindings (`OPENFMB_PSM_PROTOBUF_PYTHON` names a clone) by the
package's own `generate_models.py`, so the standard's definitions stay the authority and the package can be regenerated
when the standard moves. Each profile or model class knows its fields, their types and units, and the builders in
`profile_builders` assemble valid instances from plain values.

## Source and regeneration

The OpenFMB protobuf PSM (v2.2), from a clone of the OpenFMB Users Group's `psm-protobuf-python` repository
(https://github.com/OpenFMB-Users-Group/psm-protobuf-python) named by `OPENFMB_PSM_PROTOBUF_PYTHON`; it is the
authority for message shapes. Regeneration needs `protobuf>=6.31` on the path; the generated package needs only
pydantic.

    python src/icm/models/openfmb/generate_models.py

There is one package per OpenFMB module (`ess_module`, `solar_module`, `common_module`, ...) holding a pydantic class
per protobuf message and an `Enum` per enumeration; `PROFILES` maps the 67 profile names to their classes. The classes
follow protobuf's JSON mapping, which is what OpenFMB adapters publish: field names as in the `.proto` files
(`essReading.readingMMXU.W.net.cVal.mag`), enumerations by name, wrapper types collapsed to scalars, 64 bit integers
accepted as strings or numbers; validating with them rejects unknown fields. They serve the hand-written builders
(`profile_builders.py`), the sample generator (`generate_samples.py`, which writes example messages to
`solar_json_output/` and reuses the device mRID as the message mRID), typed test fixtures and field universes. The
edition-aware protobuf descriptors are in `interop-cm-lib-resources`.

Part of the `icm-utils` repository; depends on pydantic only.
