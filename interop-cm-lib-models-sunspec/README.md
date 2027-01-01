# interop-cm-lib-models-sunspec

SunSpec information models as pydantic classes: `icm.models.sunspec`. The classes are generated from SunSpec model definitions (`SUNSPEC_MODELS` names the SunSpec `models` repository) by the
package's own `generate_models.py`, so the standard's definitions stay the authority and the package can be regenerated
when the standard moves. Each profile or model class knows its fields, their types and units, and the builders in
`profile_builders` assemble valid instances from plain values.

## Source and regeneration

SunSpec Alliance `models/json/model_*.json`: the copy the installed `pysunspec2` package ships, or the `json` directory
of a clone of https://github.com/sunspec/models named by `SUNSPEC_MODELS` (the `pysunspec2` copy may lag the
repository).

    python src/icm/models/sunspec/generate_models.py

Run the generator as a script from this directory, so a broken generated module cannot stop regeneration. Hand-written code lives only in `common.py` and in the generators.

One module per model id (`models/model_701.py`). Group classes mirror the model's groups; repeating groups are lists.
`enum16` / `bitfield32` points get `IntEnum` / `IntFlag` classes but also accept plain ints. Point metadata (type,
size, units, scale-factor point, access, mandatory) is kept in `json_schema_extra`, and `scaled_value()` applies the
scale factor. `SunSpecDevice` is the `{model_id: model}` mapping the `sunspec` transform format uses and dispatches each
entry to its class.

Part of the `icm-utils` repository; depends on pydantic only.
