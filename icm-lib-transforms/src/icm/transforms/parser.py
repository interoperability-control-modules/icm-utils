"""Parser for transform definitions.

A definition is a *pattern*: a dict whose keys are output fields and whose values are either
transform expressions (strings), nested groups (dicts) or ``null`` (field with no known source).

Expression syntax::

    transform[<source path>](<function>(<args>), ...)

The bracketed source path is a comma separated list of segments (bare words, integers or quoted
strings) locating the value in the input message. When it is omitted the output key path is used.
Functions from :mod:`icm.transforms.functions` are applied to the value in order.

Repeated groups
---------------
An output key ending in ``[#]`` produces a list: the group beneath it is evaluated once per element
of a source list. Inside the group, a source segment ``Name[#]`` (quoted or bare) names the list and
marks the iteration point; the segments after it are looked up in each element::

    "CurveData[#]": {"xvalue": "transform[705, Crv, 0, Pt[#], V]()",
                     "yvalue": "transform[705, Crv, 0, Pt[#], Var]()"}

All expressions in the group must agree on the list. Alternatively the reserved ``"#"`` entry names
the list explicitly, and sibling paths then start with the bare segment ``#``::

    "Crv[#]": {"#": "transform[DERCurve, opModVoltVar](as_list())",
               "ActPt": "transform[#, CurveData](count())",
               "Pt[#]": {"V": "transform[#, CurveData[#], xvalue]()"}}

A ``"#"`` entry that omits its own source path (``"#": "transform(take(4))"``) applies its functions
to the implicitly named list; if no path in the group names a list either, it applies them to the
enclosing element itself (``"#": "transform(as_list())"`` turns the current message into a
one-element list). Expressions without a marker inside a repeated group are resolved against the
message root, so constants and shared fields can be repeated into every element. Groups nest: an
expression with several markers is relative to the innermost enclosing element. A repeated group
whose list is absent or empty is omitted from the output, and elements whose fields are all missing
are dropped.

Several repeated groups may feed one output list by adding a label after the marker; the lists are
concatenated in pattern order::

    "sequence[#] volt-var": {...},
    "sequence[#] volt-watt": {...}

Spread entries
--------------
A key starting with ``*`` (the rest of the key is a comment) holds an expression that produces a
group; its fields are merged into the enclosing group at that position. This is how a list of curve
points becomes numbered DNP3 point indices::

    "AO": {"246": "transform[DERCurve, opModVoltVar, CurveData](count())",
           "*points": "transform[DERCurve, opModVoltVar, CurveData](unpairs(249, xvalue, yvalue))"}

Stage input
-----------
A ``"#"`` entry at the root of a pattern rebinds the input of that stage: its expression is applied
to the whole incoming message and every other path in the pattern is then resolved against the
result. A platform driver publishes ``devices/.../all`` as ``[values, meta]``, so the device-format
patterns start with::

    "#": "transform(device_values())"

and read flat points from the values dict whether or not the ``meta`` list wrapper is present.

Parameters
----------
``TransformParser(context={...})`` binds per-resource values that expressions reach with
``param('name')`` (``transform(param('mrid'))``), such as the device mRID an OpenFMB header carries.
They are fixed when the chain is compiled; an unbound name yields MISSING and the field is dropped.
"""
import logging
import re

from convtools import conversion as c
from pyparsing import (alphas, alphanums, Combine, common, delimited_list, FollowedBy, Forward, Group, Literal,
                       Optional, QuotedString, Regex, Suppress, Word)

from . import functions, registry
from .functions import MISSING

_log = logging.getLogger(__name__)

REPEAT_SUFFIX = '[#]'
SOURCE_KEY = '#'
SPREAD_PREFIX = '*'
# "name[#]" optionally followed by a label that keeps keys unique when several groups feed one list.
_REPEAT_KEY = re.compile(r'^(?P<name>[^\[\]]*)\[#\](?:\s+(?P<label>.*\S))?\s*$')


class UnknownFunction(ValueError):
    """An expression calls a function no installed package registers."""

    def __init__(self, name: str, where: str):
        super().__init__(f'{where}: unknown transform function {name!r}.')
        self.name, self.where = name, where


class _Each:
    """Path segment marking "for each element of the list named by the preceding segments"."""
    __slots__ = ()

    def __repr__(self):
        return '<EACH>'


EACH = _Each()


def _level_label(level: int) -> str:
    """Name of the convtools label holding the element at a repetition depth (0 is the message root)."""
    return f'each{level}'


def _dotted(path) -> str:
    return '.'.join(str(p) for p in path)


def _normalize_segments(keys) -> tuple:
    """Expand ``Name[#]`` and bare ``#`` segments into (Name, EACH) / (EACH,) markers."""
    segments = []
    for key in keys:
        if isinstance(key, str):
            if key == SOURCE_KEY:
                segments.append(EACH)
                continue
            if key.endswith(REPEAT_SUFFIX):
                name = key[:-len(REPEAT_SUFFIX)]
                if not name:
                    raise ValueError(f'Empty name before {REPEAT_SUFFIX} in path {keys}.')
                segments.extend((name, EACH))
                continue
        segments.append(key)
    return tuple(segments)


class _Expr:
    """A parsed ``transform[...](...)`` expression: normalized source segments plus function conversions."""

    def __init__(self, segments: tuple, convs: list, where: tuple, depth: int = 0):
        self.segments = segments
        self.convs = convs
        self.where = where
        self.depth = depth          # number of repeated groups enclosing the expression
        parts, current = [], []
        for segment in segments:
            if segment is EACH:
                parts.append(tuple(current))
                current = []
            else:
                current.append(segment)
        parts.append(tuple(current))
        # parts[i] is the path between marker i-1 and marker i (parts[0] starts at the root); the
        # last entry is the path relative to the innermost element.
        self.parts = parts

    @property
    def markers(self) -> int:
        return len(self.parts) - 1

    @property
    def first_level(self) -> int:
        """Repetition level that the first marker refers to.

        A path that names its list from the root (``705, Crv[#], ...``) is anchored at the root: its
        first marker is level 1. A path that starts at an element (``#, ...``) is anchored at the
        innermost group: its last marker is the group's own level, so with fewer markers than
        enclosing groups the leading ``#`` still means "this group's element".
        """
        if self.markers and self.parts[0] == ():
            return self.depth - self.markers + 1
        return 1

    def prefix_at(self, level: int):
        """Path (relative to the element of ``level - 1``) naming the list iterated at ``level``, or None."""
        index = level - self.first_level
        return self.parts[index] if 0 <= index < self.markers else None

    def __repr__(self):
        return f'_Expr({self.segments!r} at {_dotted(self.where)})'


class _Repeat:
    """A parsed repeated group (output key ``name[#]``)."""

    def __init__(self, where: tuple, child, source: _Expr | None):
        self.where = where
        self.child = child      # dict node, or an _Expr for a list of scalars
        self.source = source    # the "#" entry, if any


class _Concat:
    """Several repeated groups (``name[#] label``) whose lists are concatenated into one output list."""

    def __init__(self, repeats: list):
        self.repeats = repeats


def _collect_expressions(node):
    if isinstance(node, _Expr):
        yield node
    elif isinstance(node, _Repeat):
        yield from _collect_expressions(node.child)
    elif isinstance(node, _Concat):
        for repeat in node.repeats:
            yield from _collect_expressions(repeat)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _collect_expressions(value)


def _lookup(value, path: tuple):
    """Follow ``path`` through dicts and lists, yielding MISSING if any segment is absent.

    Integer segments index lists. On dicts a segment is tried as written and then as its string or
    integer form, since JSON transport turns the integer keys of SunSpec model numbers and DNP3 point
    indices into strings.
    """
    for segment in path:
        if isinstance(value, dict):
            if segment in value:
                value = value[segment]
                continue
            alternate = str(segment) if isinstance(segment, int) else None
            if alternate is None and isinstance(segment, str) and segment.isdigit():
                alternate = int(segment)
            if alternate is not None and alternate in value:
                value = value[alternate]
                continue
            return MISSING
        elif isinstance(value, (list, tuple)) and isinstance(segment, int):
            try:
                value = value[segment]
            except IndexError:
                return MISSING
        else:
            return MISSING
    return value


def _is_populated_list(value) -> bool:
    return isinstance(value, (list, tuple)) and len(value) > 0


def _expand_spreads(group: dict) -> dict:
    """Merge the fields of spread entries ("*...") into the group at their position."""
    expanded = {}
    for k, v in group.items():
        if isinstance(k, str) and k.startswith(SPREAD_PREFIX):
            if isinstance(v, dict):
                expanded.update(v)
            elif v is not MISSING:
                _log.warning(f'Spread entry "{k}" produced {type(v).__name__} instead of a group; ignored.')
        else:
            expanded[k] = v
    # A group whose only content was spreads that produced nothing is treated as absent.
    return expanded if expanded or not group else MISSING


def _concat(*lists):
    items = [item for lst in lists if isinstance(lst, list) for item in lst]
    return items if items else MISSING


def drop_missing(value):
    """Recursively remove MISSING fields from a transform result and prune groups and lists left empty."""
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            v = drop_missing(v)
            if v is MISSING or (isinstance(v, (dict, list)) and not v and value[k]):
                continue
            cleaned[k] = v
        return cleaned
    if isinstance(value, list):
        cleaned = []
        for original in value:
            v = drop_missing(original)
            if v is MISSING or (isinstance(v, (dict, list)) and not v and original):
                continue
            cleaned.append(v)
        return cleaned
    return value


WILDCARD = '*'


def _normalize_path(segments) -> tuple[str, ...]:
    """Paths as compared by field maps: string segments, iteration markers as wildcards."""
    return tuple(WILDCARD if seg is EACH else str(seg) for seg in segments)


def path_matches(a: tuple, b: tuple) -> bool:
    """Whether two normalized paths denote the same field; a wildcard or list index on either side matches
    any segment in the other (``705.Crv.0.Pt.*.V`` is a field of ``705.Crv.*.Pt.*.V``)."""
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if x == y or x == WILDCARD or y == WILDCARD:
            continue
        if (x.isdigit() and y == WILDCARD) or (y.isdigit() and x == WILDCARD):
            continue
        return False
    return True


def expand_groups(fields: set[tuple], universe: set[tuple]) -> set[tuple]:
    """``fields`` with every group path (one ``universe`` knows fields strictly beneath) replaced by those
    fields, so a chain that starts with a whole-group copy is scored on the leaf fields the copy carries.
    One pass over the universe; paths with wildcards are never groups."""
    groups = {f for f in fields if f and WILDCARD not in f}
    if not groups:
        return set(fields)
    beneath: dict[tuple, set[tuple]] = {}
    for field in universe:
        for length in range(1, len(field)):
            prefix = field[:length]
            if prefix in groups:
                beneath.setdefault(prefix, set()).add(field)
    expanded = set(fields)
    for group, members in beneath.items():
        expanded.discard(group)
        expanded |= members
    return expanded


class FieldMapping:
    """One source field carried to one target field with a fidelity between 0 (lost) and 1 (exact)."""
    __slots__ = ('source', 'target', 'fidelity', 'functions')

    def __init__(self, source: tuple, target: tuple, fidelity: float, functions: tuple = ()):
        self.source, self.target, self.fidelity, self.functions = source, target, fidelity, functions

    def __repr__(self):
        return f'FieldMapping({".".join(self.source)} -> {".".join(self.target)} @ {self.fidelity:.2f})'


def _wild_positions(path: tuple) -> frozenset:
    return frozenset(i for i, seg in enumerate(path) if seg == WILDCARD)


def _blank(path: tuple, positions: frozenset) -> tuple:
    return tuple(WILDCARD if i in positions else seg for i, seg in enumerate(path))


class _PathIndex:
    """Mappings indexed so that matching a path against thousands of candidates compares only the few
    that can match.

    Two paths match when every segment is equal or one side has a wildcard (list indices count as
    wildcards, see :func:`path_matches`). Mappings are grouped by length and wildcard positions; for a
    query, each group is probed with the query blanked at the group's wildcard positions and its own,
    through a dict built lazily per blanking pattern.
    """

    def __init__(self, mappings, key):
        self._groups: dict[tuple, list] = {}          # (length, wildcard positions) -> mappings
        self._key = key
        self._lookups: dict[tuple, dict] = {}         # (length, positions, blank set) -> blanked path -> mappings
        for m in mappings:
            path = key(m)
            self._groups.setdefault((len(path), _wild_positions(path)), []).append(m)

    def _table(self, group: tuple, blank: frozenset) -> dict:
        table = self._lookups.get((group, blank))
        if table is None:
            table = {}
            for m in self._groups[group]:
                table.setdefault(_blank(self._key(m), blank), []).append(m)
            self._lookups[(group, blank)] = table
        return table

    def candidates(self, path: tuple):
        query_wild = _wild_positions(path)
        for group in self._groups:
            if group[0] != len(path):
                continue
            blank = group[1] | query_wild
            yield from self._table(group, blank).get(_blank(path, blank), ())


class FieldMap:
    """What a transform carries: its field mappings and the target fields it declares but cannot fill.

    Built by :meth:`TransformParser.field_map`. Maps compose along a chain of transforms, which is how
    the registry scores candidate paths without running them.
    """

    def __init__(self, mappings: list[FieldMapping], nulls: list[tuple]):
        self.mappings = mappings
        self.nulls = nulls
        self._by_source = _PathIndex(mappings, lambda m: m.source)
        # Plain copies of a whole group (no wildcard on either side): they carry every field beneath the group.
        self._group_copies: dict[tuple, list[FieldMapping]] = {}
        # Mappings reading beneath a group, by the group's path: what a preceding whole-group copy feeds.
        self._beneath: dict[tuple, list[FieldMapping]] = {}
        for m in mappings:
            if m.source and WILDCARD not in m.source and WILDCARD not in m.target:
                self._group_copies.setdefault(m.source, []).append(m)
            for length in range(1, len(m.source)):
                prefix = m.source[:length]
                if WILDCARD not in prefix:
                    self._beneath.setdefault(prefix, []).append(m)

    def sources(self) -> set[tuple]:
        return {m.source for m in self.mappings}

    def targets(self) -> set[tuple]:
        return {m.target for m in self.mappings}

    def compose(self, following: 'FieldMap') -> 'FieldMap':
        """The map of this transform followed by ``following``: fields survive only if the second transform
        picks up the field the first produced, and fidelities multiply. A following mapping that copies a whole
        group (``"essReading": "transform[essReading]()"``) picks up every field beneath that group, and a
        preceding whole-group copy (a profile wrapper's ``"essControl": "transform[essControl]()"``) feeds every
        following mapping that reads beneath the group."""
        composed = []
        for m in self.mappings:
            for n in following._by_source.candidates(m.target):
                if path_matches(m.target, n.source):
                    composed.append(FieldMapping(m.source, n.target, m.fidelity * n.fidelity, m.functions + n.functions))
            if WILDCARD not in m.target:
                for n in following._beneath.get(m.target, ()):
                    composed.append(FieldMapping(m.source + n.source[len(m.target):], n.target, m.fidelity * n.fidelity,
                                                 m.functions + n.functions))
            for length in range(1, len(m.target)):
                prefix = m.target[:length]
                for n in following._group_copies.get(prefix, ()):
                    composed.append(FieldMapping(m.source, n.target + m.target[length:], m.fidelity * n.fidelity,
                                                 m.functions + n.functions))
        return FieldMap(composed, list(following.nulls))

    def retention(self, fields: set[tuple] | None = None) -> float:
        """Fraction of ``fields`` (default: this map's own sources) that reach a target, weighted by the best
        fidelity each achieves. A plain copy of a whole group (``"essReading": "transform[essReading]()"``)
        carries every field beneath the group, so those fields count as retained at the copy's fidelity."""
        universe = self.sources() if fields is None else set(fields)
        if not universe:
            return 1.0
        total = 0.0
        for field in universe:
            total += self.fidelity_of(field)
        return total / len(universe)

    def fidelity_of(self, field: tuple) -> float:
        """Best fidelity at which one source field reaches a target: by a mapping of the field itself or by a
        whole-group copy of a group enclosing it; 0 when nothing carries it."""
        best = max((m.fidelity for m in self._by_source.candidates(field) if path_matches(m.source, field)),
                   default=0.0)
        for length in range(1, len(field)):
            for m in self._group_copies.get(field[:length], ()):
                best = max(best, m.fidelity)
        return best

    def __repr__(self):
        return f'FieldMap({len(self.mappings)} mappings, {len(self.nulls)} nulls)'


class TransformParser:
    def __init__(self, context: dict | None = None):
        # The registers the compiled expressions read besides their own field (scale_reg('W_SF') and the like): a
        # consumer that assembles messages needs them present as much as the fields themselves. Each is also
        # recorded with the stage it is read in, whether its path is absolute ('/...') and the expression's depth,
        # so source_references() can trace a later stage's reference back to the fields of the chain's input.
        self.register_references: set[str] = set()
        self._reference_records: set[tuple[int, bool, int, str]] = set()
        self._stage = 0
        self.function_call = self.setup_function_call()
        # Per-resource values for param(); bound while each expression is parsed (see _parse_expression).
        self.context = dict(context or {})

    @staticmethod
    def setup_function_call():
        # Numbers become int or float (signed, decimal or scientific), so scale(0.001) and add(-5) parse. A
        # digit run followed by a letter or underscore is a bare identifier such as the point name 701_W.
        number = common.number + ~FollowedBy(Regex(r'[A-Za-z_]'))
        # Quoted strings (either quote style) may contain any characters, so path segments such as
        # 'RegClas[1]' or "DateTgt[Date]" that are not valid bare identifiers can still be expressed.
        string_literal = QuotedString('"') | QuotedString("'")
        # A bare segment may carry the repetition marker (Pt[#]) or be the marker alone (#).
        variable = Combine(Word(alphanums + '_.') + Optional(Literal(REPEAT_SUFFIX))) | Literal(SOURCE_KEY)
        expression = Forward()

        argument = expression | number | string_literal | variable
        argument_list = delimited_list(argument)
        function_name = Word(alphas, alphanums + "_")
        function_call = (function_name
                         + Optional(Group(Suppress("[") + argument_list + Suppress("]")), default=[])
                         + Suppress("(") + Optional(argument_list) + Suppress(")"))
        # Define what an expression can be
        expression <<= function_call | number | string_literal | variable
        return function_call

    # TODO: Make inverse pipelines along these lines:
    #  pipeline = build_pipeline_from_conv_list(trans_conv_list)
    #  inverse_pipeline = build_pipeline_from_conv_list([t.inverse for t in reversed(trans_conv_list)])
    #  print(pipeline.execute(4))  # 37
    #  print(inverse_pipeline.execute(37))  # 4

    @staticmethod
    def _apply_functions(source, convs):
        """Pipe a source conversion through the function conversions, skipping them when the source is MISSING. A
        source value of None (a point the device reported without a value) is treated as MISSING too, so the field is
        omitted from the output instead of an arithmetic function raising on it and taking the whole message down."""
        if not convs:
            return source
        pipeline = source.pipe(c.if_(c.this.is_(None), MISSING, c.this))
        for conv in convs:
            if isinstance(conv, _Expr):
                raise TypeError(f'Nested transform() calls are not supported ({conv!r}).')
            if isinstance(conv, (functions._Literal, functions._RegName)):
                raise TypeError(f'{conv!r} marks an argument of a function over several registers; it is not a function.')
            pipeline = pipeline.pipe(c.if_(c.this.is_(MISSING), c.this, conv))
        return pipeline

    def _make_parse_action(self, default_keys: tuple, where: tuple, depth: int):
        def handle_function_call(tokens):
            name, args = tokens[0], list(tokens[2:])
            keys = tuple(tokens[1]) if tokens[1] else default_keys
            if name == "transform":
                return _Expr(_normalize_segments(keys), args, where, depth)
            entry = registry.get(name)
            if entry is None:
                raise UnknownFunction(name, _dotted(where))
            conv = entry.factory(*args)
            if conv is not None and not isinstance(conv, (functions._Literal, functions._RegName)):
                conv.transform_call = (entry.name, tuple(args))    # for field_map() fidelity accounting
                references = set(getattr(conv, 'references', ()) or ())
                self.register_references |= references
                quoted = {arg for arg in args if isinstance(arg, str)}
                for name in references:
                    self._reference_records.add((self._stage, f'/{name}' in quoted, depth, name))
            return conv
        return handle_function_call

    # ---- Phase 1: parse the pattern into a tree of dicts, _Expr and _Repeat nodes ----

    def _parse_expression(self, text: str, where: tuple, depth: int, default_keys: tuple | None = None):
        keys = where if default_keys is None else default_keys
        self.function_call.set_parse_action(self._make_parse_action(keys, where, depth))
        token = functions.scope_label.set(_level_label(depth))
        context_token = functions.parse_context.set(self.context)
        try:
            result = self.function_call.parse_string(text, parse_all=True)[0]
        finally:
            functions.parse_context.reset(context_token)
            functions.scope_label.reset(token)
        if result is not None and not isinstance(result, _Expr):
            # A bare library function call applies to the whole current input.
            result = _Expr((), [result], where, depth)
        return result

    def _parse_repeat(self, value, where: tuple, depth: int, name: str) -> _Repeat | None:
        if not name:
            raise ValueError(f'Empty name before {REPEAT_SUFFIX} at {_dotted(where)}.')
        source = None
        if isinstance(value, str):
            child = self._parse_expression(value, where, depth + 1)
        elif isinstance(value, dict):
            value = dict(value)
            source_text = value.pop(SOURCE_KEY, None)
            if source_text is not None:
                if not isinstance(source_text, str):
                    raise TypeError(f'The "{SOURCE_KEY}" entry at {_dotted(where)} must be a transform expression.')
                source = self._parse_expression(source_text, where + (SOURCE_KEY,), depth, default_keys=())
            child = self._parse_pattern(value, where, depth + 1)
            if not child:
                _log.debug(f'Repeated group {_dotted(where)} has no mapped fields; it will not be produced.')
                return None
        else:
            raise TypeError(f'Repeated group values must be a transform expression (str) or a group (dict). '
                            f'Got {type(value).__name__} at {_dotted(where)}.')
        return _Repeat(where, child, source)

    def _parse_pattern(self, pattern: dict, path: tuple = (), depth: int = 0) -> dict:
        """Recursively parse a pattern (see the module docstring).

        Values that are strings are transform expressions. Values that are dicts are nested groups
        (e.g., 61850 logical nodes or SunSpec model numbers) and are parsed recursively, producing a
        nested output structure. Null values are skipped. When an expression omits the bracketed
        input path, the full path of output keys down to that expression is used as the input path.
        Keys ending in ``[#]`` are repeated groups; ``depth`` counts the enclosing repeated groups.
        """
        parsed = {}
        for k, v in pattern.items():
            key_path = path + (k,)
            if k == SOURCE_KEY:
                raise ValueError(f'"{SOURCE_KEY}" is only allowed directly inside a repeated group '
                                 f'("name{REPEAT_SUFFIX}"), at {_dotted(key_path)}.')
            if v is None:
                # A null marks an output field with no known source. It is omitted from the output.
                _log.debug(f'No transform defined for {_dotted(key_path)}; it will not be produced.')
                continue
            repeat_key = _REPEAT_KEY.match(k) if isinstance(k, str) else None
            if repeat_key:
                name = repeat_key.group('name')
                node = self._parse_repeat(v, key_path, depth, name)
                if node is None:
                    continue
                existing = parsed.get(name)
                if existing is None:
                    parsed[name] = node
                elif isinstance(existing, _Concat):
                    existing.repeats.append(node)
                elif isinstance(existing, _Repeat):
                    parsed[name] = _Concat([existing, node])
                else:
                    raise ValueError(f'{_dotted(path + (name,))} is defined both as a field and as a repeated group.')
            elif isinstance(k, str) and k.startswith(SPREAD_PREFIX):
                if not isinstance(v, str):
                    raise TypeError(f'Spread entries ("{SPREAD_PREFIX}...") must be transform expressions that '
                                    f'produce a group. Got {type(v).__name__} at {_dotted(key_path)}.')
                parsed[k] = self._parse_expression(v, key_path, depth, default_keys=())
            elif k in parsed and isinstance(parsed[k], (_Repeat, _Concat)):
                raise ValueError(f'{_dotted(key_path)} is defined both as a field and as a repeated group.')
            elif isinstance(v, dict):
                group = self._parse_pattern(v, key_path, depth)
                if group:
                    parsed[k] = group
                else:
                    _log.debug(f'Group {_dotted(key_path)} has no mapped fields; it will not be produced.')
            elif isinstance(v, str):
                parsed[k] = self._parse_expression(v, key_path, depth)
            else:
                raise TypeError(f'Pattern values must be transform expressions (str) or nested '
                                f'groups (dict). Got {type(v).__name__} at {_dotted(key_path)}.')
        return parsed

    # ---- Phase 2: build convtools conversions from the tree ----

    def _build_expression(self, expr: _Expr, depth: int):
        if expr.markers > depth:
            raise ValueError(f'{_dotted(expr.where)}: the path {expr.segments} uses an iteration marker '
                             f'outside of a repeated group ("name{REPEAT_SUFFIX}").')
        # After its last marker the path is relative to that level's element: the current input when
        # that is the group the expression sits in, or a labelled enclosing element otherwise.
        last_level = expr.first_level + expr.markers - 1 if expr.markers else 0
        base = c.this if last_level == depth else c.label(_level_label(last_level))
        suffix = expr.parts[-1]
        # If the source path is absent from the input, yield MISSING instead of raising. The functions
        # are only applied when a value was actually found. MISSING fields are removed from the result
        # by drop_missing() after each pattern stage.
        source = c.call_func(_lookup, base, suffix) if suffix else base
        return self._apply_functions(source, expr.convs)

    @staticmethod
    def _repeat_source(node: _Repeat, level: int) -> tuple[str, tuple | None]:
        """How a repeated group finds its list, validating the definition.

        Returns ``('explicit', None)`` when the "#" entry names the list, ``('named', prefix)`` when the
        sibling paths name it (a "#" entry may add functions), or ``('element', None)`` when a "#" entry
        with functions only turns the enclosing element into the list.
        """
        where = _dotted(node.where)
        prefixes = {prefix for prefix in (e.prefix_at(level) for e in _collect_expressions(node.child))
                    if prefix is not None}
        named = prefixes - {()}
        if node.source is not None and node.source.segments:
            if named:
                raise ValueError(f'{where}: the group has an explicit "{SOURCE_KEY}" source, so paths inside it '
                                 f'must start with "{SOURCE_KEY}" instead of naming the list; got {sorted(named)}.')
            return 'explicit', None
        if named:
            if len(named) > 1:
                raise ValueError(f'{where}: expressions disagree about the list to iterate: {sorted(named)}.')
            if () in prefixes:
                raise ValueError(f'{where}: some paths start with "{SOURCE_KEY}" while others name the list '
                                 f'{sorted(named)}.')
            (prefix,) = named
            return 'named', prefix
        if node.source is not None:
            return 'element', None
        if prefixes:
            raise ValueError(f'{where}: paths start with "{SOURCE_KEY}" but the group has no "{SOURCE_KEY}" entry.')
        raise ValueError(f'{where}: repeated group has no source list. Mark the list in a path '
                         f'("Name{REPEAT_SUFFIX}") or add a "{SOURCE_KEY}" entry.')

    def _build_repeat(self, node: _Repeat, depth: int):
        level = depth + 1
        kind, prefix = self._repeat_source(node, level)
        if kind == 'explicit':
            source = self._build_expression(node.source, depth)
        elif kind == 'named':
            source = c.call_func(_lookup, c.this, prefix)
            if node.source is not None:
                source = self._apply_functions(source, node.source.convs)
        else:
            # "#" with functions only and no named list: the enclosing element itself is the source.
            source = self._apply_functions(c.this, node.source.convs)
        element = c.this.pipe(self._build(node.child, level), label_input=_level_label(level))
        return source.pipe(c.if_(c.call_func(_is_populated_list, c.this),
                                 c.this.iter(element).as_type(list),
                                 c.naive(MISSING)))

    def _build(self, node, depth: int):
        if isinstance(node, dict):
            group = c({k: self._build(v, depth) for k, v in node.items()})
            if any(isinstance(k, str) and k.startswith(SPREAD_PREFIX) for k in node):
                group = group.pipe(c.call_func(_expand_spreads, c.this))
            return group
        if isinstance(node, _Concat):
            return c.call_func(_concat, *[self._build_repeat(r, depth) for r in node.repeats])
        if isinstance(node, _Repeat):
            return self._build_repeat(node, depth)
        if isinstance(node, _Expr):
            return self._build_expression(node, depth)
        return c.naive(node)   # An unknown function parsed to None.

    # ---- Field maps: what a transform carries, without executing it ----

    @staticmethod
    def _expression_fidelity(expr: _Expr) -> tuple[float, tuple]:
        fidelity, names = 1.0, []
        for conv in expr.convs:
            name = getattr(conv, 'transform_call', ('?',))[0]
            names.append(name)
            fidelity *= registry.fidelity_of(conv, name)
        return fidelity, tuple(names)

    def _expression_source(self, expr: _Expr, element_paths: list[tuple]) -> tuple:
        """Full normalized source path of an expression given the source paths of the enclosing elements."""
        if expr.markers > len(element_paths) - 1:
            raise ValueError(f'{_dotted(expr.where)}: the path {expr.segments} uses an iteration marker '
                             f'outside of a repeated group ("name{REPEAT_SUFFIX}").')
        if expr.markers and expr.parts[0] == ():
            # Anchored at an element: the enclosing element's path plus the remaining parts, with a wildcard
            # for each further iteration.
            path = element_paths[expr.first_level]
            for part in expr.parts[1:-1]:
                path = path + _normalize_path(part) + (WILDCARD,)
            path = path + _normalize_path(expr.parts[-1])
        else:
            path = _normalize_path(expr.segments)
        for conv in expr.convs:
            name, args = getattr(conv, 'transform_call', ('?', ()))
            if name == 'immediate':
                # immediate('a', 'b') reads a.b of one element of the list at the path: a field beneath it.
                path = path + (WILDCARD,) + tuple(str(a) for a in args)
        return path

    def _map_node(self, node, target: tuple, element_paths: list[tuple], group_fidelity: float,
                  mappings: list, nulls: list, series_stack: list | None = None):
        # series_stack[level]: for a repeated group whose list is built by series(), the concrete point names
        # behind each record field, so that those points are reported as sources rather than a wildcard.
        series_stack = series_stack if series_stack is not None else [None]
        if isinstance(node, dict):
            for key, child in node.items():
                if isinstance(key, str) and key.startswith(SPREAD_PREFIX):
                    self._map_node(child, target + (WILDCARD,), element_paths, group_fidelity, mappings, nulls, series_stack)
                else:
                    self._map_node(child, target + (str(key),), element_paths, group_fidelity, mappings, nulls, series_stack)
        elif isinstance(node, _Concat):
            for repeat in node.repeats:
                self._map_node(repeat, target, element_paths, group_fidelity, mappings, nulls, series_stack)
        elif isinstance(node, _Repeat):
            level = len(element_paths)
            fidelity = group_fidelity
            kind, prefix = self._repeat_source(node, level)
            if kind == 'explicit':
                list_path = self._expression_source(node.source, element_paths)
            elif kind == 'named':
                list_path = element_paths[-1] + _normalize_path(prefix)
            else:
                list_path = element_paths[-1]
            series_fields = None
            if node.source is not None:
                source_fidelity, names = self._expression_fidelity(node.source)
                fidelity *= source_fidelity
                wraps = 'as_list' in names
                for conv in node.source.convs:
                    series_fields = getattr(conv, 'series_fields', series_fields)
            else:
                wraps = False
            element = list_path if wraps else list_path + (WILDCARD,)
            self._map_node(node.child, target + (WILDCARD,), element_paths + [element], fidelity, mappings, nulls,
                           series_stack + [series_fields])
        elif isinstance(node, _Expr):
            fidelity, names = self._expression_fidelity(node)
            if node.markers and node.parts[0] == () and len(node.parts) == 2 and len(node.parts[-1]) == 1:
                fields = series_stack[node.first_level] if node.first_level < len(series_stack) else None
                if fields and node.parts[-1][0] in fields:
                    for point in fields[node.parts[-1][0]]:
                        mappings.append(FieldMapping((point,), target, fidelity * group_fidelity, names))
                    return
            source = self._expression_source(node, element_paths)
            mappings.append(FieldMapping(source, target, fidelity * group_fidelity, names))
        elif node is None:
            pass

    @staticmethod
    def _collect_nulls(pattern: dict, path: tuple, nulls: list) -> None:
        """Record the normalized target paths of null (unmapped) fields, recursing into groups."""
        for k, v in pattern.items():
            if k == SOURCE_KEY:
                continue
            repeated = isinstance(k, str) and _REPEAT_KEY.match(k)
            name = repeated.group('name') if repeated else str(k)
            key_path = path + (name,) + ((WILDCARD,) if repeated else ())
            if v is None:
                nulls.append(key_path)
            elif isinstance(v, dict):
                TransformParser._collect_nulls(v, key_path, nulls)

    def _split_stage_input(self, schema: dict) -> tuple[dict, _Expr | None]:
        """Separate a pattern's root ``"#"`` entry (the stage input rebind, see the module docstring) from
        the fields it maps. Returns the pattern without it and the parsed rebind expression, or None."""
        if SOURCE_KEY not in schema:
            return schema, None
        schema = dict(schema)
        text = schema.pop(SOURCE_KEY)
        if not isinstance(text, str):
            raise TypeError(f'The root "{SOURCE_KEY}" entry must be a transform expression rebinding the stage input.')
        return schema, self._parse_expression(text, (SOURCE_KEY,), 0, default_keys=())

    def field_map(self, schemas) -> FieldMap:
        """Analyse a pattern (or chain of patterns) without executing it: which source fields reach which
        target fields, at what fidelity, and which target fields are declared but unmapped (``null``)."""
        schemas = schemas if isinstance(schemas, list) else [schemas]
        result = None
        for self._stage, schema in enumerate(schemas):
            nulls: list[tuple] = []
            # The stage input rebind does not move source paths (device_values() keeps the point names), so
            # the field map ignores it.
            schema, _ = self._split_stage_input(schema)
            self._collect_nulls(schema, (), nulls)
            parsed = self._parse_pattern(schema)
            mappings: list[FieldMapping] = []
            self._map_node(parsed, (), [()], 1.0, mappings, nulls)
            stage = FieldMap(mappings, nulls)
            result = stage if result is None else result.compose(stage)
        return result if result is not None else FieldMap([], [])

    def source_references(self, schemas) -> set[str]:
        """The fields of the chain's input that its register references depend on (the first segment of each).

        A reference in the first stage names a field of the input itself (``scale_reg_pow_10('/701_Hz_SF')``). A
        reference in a later stage names a field of that stage's input, which the stages before it produce: it is
        traced back through their field maps to the input fields it comes from (``'/702.VNom'`` in a SunSpec stage
        comes from a device's ``702_VNom``). A later reference that no earlier field reaches is left out, as is a
        relative reference nested inside a later stage's element, whose scope a field map cannot follow.
        Parses ``schemas`` (see :meth:`field_map`) if they have not been parsed by this parser yet."""
        schemas = schemas if isinstance(schemas, list) else [schemas]
        self.field_map(schemas)                         # records the references of every stage
        result: set[str] = set()
        earlier: dict[int, FieldMap] = {}
        for stage, absolute, depth, name in sorted(self._reference_records):
            if stage >= len(schemas):
                continue
            path = tuple(segment for segment in name.split('.') if segment)
            if not path:
                continue
            if stage == 0:
                result.add(path[0])
                continue
            if not absolute and depth > 0:
                continue
            if stage not in earlier:
                earlier[stage] = self.field_map(schemas[:stage])
            for mapping in earlier[stage].mappings:
                n = len(mapping.target)
                if mapping.source and n <= len(path) and path_matches(mapping.target, path[:n]):
                    result.add(str(mapping.source[0]))
        return result

    def build_transform_from_schema(self, schemas):
        _log.debug(f'Building transform from schema: {schemas}')
        schemas = schemas if isinstance(schemas, list) else [schemas]
        # An empty chain (no transform needed, see TransformRegistry.lookup) compiles to the identity.
        pipeline = None
        for self._stage, s in enumerate(schemas):
            s, stage_input = self._split_stage_input(s)
            parsed_schema = self._parse_pattern(s)
            _log.debug(f'Placing in pipeline: {parsed_schema}')
            stage = (c.this.pipe(self._build(parsed_schema, 0), label_input=_level_label(0))
                     .pipe(c.call_func(drop_missing, c.this)))
            if stage_input is not None:
                # Rebind first, so the root label (reached by '/...' paths) is the rebound input.
                stage = c.this.pipe(self._build_expression(stage_input, 0)).pipe(stage)
            pipeline = pipeline.pipe(stage) if pipeline else stage
        return pipeline if pipeline is not None else c.this.pipe(c.this)
