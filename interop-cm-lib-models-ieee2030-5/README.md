# interop-cm-lib-models-ieee2030-5

IEEE 2030.5 (SEP2) models as pydantic classes: `icm.models.ieee2030_5`. The classes are generated from the IEEE 2030.5 XSD (`IEEE2030_5_SCHEMAS` names the schema directory) by the
package's own `generate_models.py`, so the standard's definitions stay the authority and the package can be regenerated
when the standard moves. Each profile or model class knows its fields, their types and units, and the builders in
`profile_builders` assemble valid instances from plain values.

## Source and regeneration

The IEEE 2030.5 `sep.xsd` schema from the standard's supplemental material, editions 2013, 2018 and 2023. It is IEEE
copyright and not in the repository: obtain it from IEEE and point `IEEE2030_5_SCHEMAS` at a directory with one folder
per edition named by year (`2013/`, `2018/`, `2023/`), each holding that edition's `sep.xsd` at any depth. The
enumerations come from Eclipse VOLTTRON's transcription, vendored under `sources/ieee2030_5/` (see `SOURCE.md` there),
because the schema documents them in prose.

    pip install "xsdata[cli]==25.7"
    python src/icm/models/ieee2030_5/generate_models.py

The committed models were rendered with xsdata 25.7; later xsdata releases render the schema differently (required
markers, docstrings). Run the generator as a script from this directory, so a broken generated module cannot stop regeneration. Hand-written code lives only in `common.py` and in the generators.

`sep.py` has every type of the newest edition (2023) with the schema's inheritance, element and attribute names,
descriptions and integer bounds; hex-binary values are hex strings. Simple-content wrappers (`PerCent`,
`PowerOfTenMultiplierType`, the 2023 `*ControlType` setpoints with their `disabled` attribute) are folded to their
scalar, recorded in the field's metadata, so a setpoint is a number as on the wire; the `schemaVer` attribute every 2023
root element carries is an optional attribute of the type; the `*_r2_3` revision markers are kept but flagged. Every
field is optional so partial payloads validate, and `missing_required()` reports what the schema would still demand.
`editions.py` records, per edition, every type with its members, the XML namespace, the curve types and the
control-mode bits, so a remote speaking 2013 or 2018 is a profile of the same models (`EDITIONS`, `fields_of`,
`available_in`). Builders are generated for resources, not for `*Link` or `*List` containers.

Part of the `icm-utils` repository; depends on pydantic only.
