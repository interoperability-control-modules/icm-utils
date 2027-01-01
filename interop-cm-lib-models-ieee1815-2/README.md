# interop-cm-lib-models-ieee1815-2

IEEE 1815.2 (DNP3) point models as pydantic classes: `icm.models.ieee1815_2`. The classes are generated from the IEEE 1815.2 test tool's profile vendored in `sources/ieee1815_2/` by the
package's own `generate_models.py`, so the standard's definitions stay the authority and the package can be regenerated
when the standard moves. Each profile or model class knows its fields, their types and units, and the builders in
`profile_builders` assemble valid instances from plain values.

## Source and regeneration

The `full.json` profile of the IEEE 1815.2 test tool (pnnl/ieee-std-1815-2-test-tool), reconciled from two of its
versions and vendored under `sources/ieee1815_2/`; `SOURCE.md` there records how. Nothing external is needed.

    python src/icm/models/ieee1815_2/generate_models.py

Run the generator as a script from this directory, so a broken generated module cannot stop regeneration. Hand-written code lives only in `common.py` and in the generators.

`points.py` has an `IntEnum` per point type named by IEC 61850 identifier (`AI.DGEN_WMaxRtg == 4`) and a `POINTS`
registry of `PointDefinition` metadata. `profiles.py` has one class per function group (`Nameplate`, `VoltVar`,
`Curve`, `Scheduling`, ...) split into `AI` / `AO` / `BI` / `BO` / `CTR` sub-models, plus `Meter`, `Inverter`,
`Battery` and `DERUnit` blocks that resolve indexes by instance number. `to_points()` / `from_points()` convert to and
from the flat `PointDatabase`, whose `inputs()` and `outputs()` match the `1815.2.inputs` and `1815.2.outputs` formats.

Part of the `icm-utils` repository; depends on pydantic only.
