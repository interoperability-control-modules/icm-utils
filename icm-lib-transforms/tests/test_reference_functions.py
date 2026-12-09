"""target(), percent_of / from_percent_of, first_nonzero_of, reciprocal, pick, curve_points and curve_x_percent_of."""
import pytest

from icm.transforms import functions as f
from icm.transforms.parser import TransformParser
from icm.transforms.value import MISSING


def build(pattern, **context):
    parser = TransformParser(context=context)
    return parser, parser.build_transform_from_schema(pattern)


def run_with_target(transform, message, values):
    token = f.target_values.set(values)
    try:
        return transform.execute(message)
    finally:
        f.target_values.reset(token)


VREF = "transform[AO, 0](add_reg('/AO.1'), percent_of(target('sunspec', '702.VNom', 'vnom')))"


def test_target_is_read_when_the_chain_runs_not_when_it_is_built():
    parser, t = build({'VRef': VREF})
    message = {'AO': {'0': 240, '1': 0}}
    assert parser.target_references == {('sunspec', '702.VNom')}
    assert run_with_target(t, message, {'sunspec': {'702': {'VNom': 240}}}) == {'VRef': 100.0}
    assert run_with_target(t, message, {'sunspec': {'702': {'VNom': 120}}}) == {'VRef': 200.0}   # same compiled chain


def test_target_falls_back_to_the_parameter_then_drops_the_field():
    _, with_param = build({'VRef': VREF}, vnom=230)
    assert with_param.execute({'AO': {'0': 230, '1': 0}}) == {'VRef': 100.0}
    _, without = build({'VRef': VREF})
    assert without.execute({'AO': {'0': 230, '1': 0}}) == {}


def test_percent_of_never_passes_the_unconverted_value():
    _, t = build({'P': "transform[AO, 0](percent_of('/X.ref'))"})
    assert t.execute({'AO': {'0': 120}, 'X': {'ref': 240}}) == {'P': 50.0}
    assert t.execute({'AO': {'0': 120}, 'X': {}}) == {}
    assert t.execute({'AO': {'0': 120}, 'X': {'ref': 0}}) == {}


def test_from_percent_of_and_the_inverses():
    _, t = build({'V': "transform[VRef](from_percent_of('/VNom'))"})
    assert t.execute({'VRef': 100, 'VNom': 240}) == {'V': 240.0}
    conv = f.percent_of(240)
    assert conv.inverse.execute(50) == 120.0 and f.from_percent_of(240).inverse.execute(120) == 50.0


CURVE = "transform[AO](curve_x_percent_of('247', 249, '/AO.0', '/AO.1'))"


@pytest.mark.parametrize('units, expected', [(29, 92.5), (129, 222), (1, None), (None, None)])
def test_curve_x_percent_of_follows_the_x_units(units, expected):
    _, t = build({'Crv': CURVE})
    buffer = {'0': 230, '1': 10, '249': 222, '250': 44, '251': 240, '252': 0}
    if units is not None:
        buffer['247'] = units
    out = t.execute({'AO': buffer})
    if expected is None:
        assert out == {}
    else:
        assert out['Crv']['249'] == expected and out['Crv']['250'] == 44     # Y values are not touched


def test_curve_x_percent_of_needs_the_reference_for_volts():
    assert f._curve_x_percent_of({'247': 29, '249': 221}, '247', 249, MISSING, None, 29, 129) is MISSING


def test_target_alternatives_skip_unset_and_zero_references():
    _, t = build({'VRef': "transform[AO, 0](percent_of(target('sunspec', '702.VNom|702.VNomRtg', 'vnom')))"}, vnom=200)
    message = {'AO': {'0': 240}}
    assert run_with_target(t, message, {'sunspec': {'702': {'VNom': 0, 'VNomRtg': 240}}}) == {'VRef': 100.0}
    assert run_with_target(t, message, {'sunspec': {'702': {'VNom': 120, 'VNomRtg': 240}}}) == {'VRef': 200.0}
    assert run_with_target(t, message, {'sunspec': {'702': {}}}) == {'VRef': 120.0}               # the vnom parameter


def test_first_nonzero_of():
    _, t = build({'AO': {'0': "transform[705, VRef](from_percent_of(first_nonzero_of('/702.VNom', '/702.VNomRtg')))"}})
    assert t.execute({'702': {'VNom': 0, 'VNomRtg': 240}, '705': {'VRef': 100}}) == {'AO': {'0': 240.0}}
    assert t.execute({'702': {}, '705': {'VRef': 100}}) == {}


def test_reciprocal_and_a_many_to_one_map():
    assert f.reciprocal().execute(20) == 0.05 and f.reciprocal().inverse.execute(0.05) == 20.0
    _, t = build({'K': "transform[G](reciprocal())"})
    assert t.execute({'G': 0}) == {}
    _, t = build({'InvSt': "transform[St](map(2, 2, 5, 2, 6, 3))"})                # many to one: no inverse
    assert t.execute({'St': 5.0}) == {'InvSt': 2} and t.execute({'St': 98}) == {}


def test_plus_minus_and_a_parameter_as_an_operand():
    _, t = build({'Hz': "transform[D](plus(first_nonzero_of('/N', param('nominal_frequency'))))"}, nominal_frequency=50)
    assert t.execute({'D': 0.036, 'N': 60}) == {'Hz': 60.036}
    assert t.execute({'D': 0.036}) == {'Hz': 50.036}                                  # the parameter stands in
    _, bare = build({'Hz': "transform[D](plus(first_nonzero_of('/N', param('nominal_frequency'))))"})
    assert bare.execute({'D': 0.036}) == {}                                          # no nominal: no value
    assert f.minus(60).execute(59.964) == pytest.approx(-0.036) and f.minus(60).inverse.execute(-0.036) == pytest.approx(59.964)


def test_reference_paths_are_recorded_as_registers_the_chain_reads():
    """A quoted register path given as a reference is a register the chain reads: an assembler has to know it, so a
    merge carries it and a seed asks for it. Numbers are not registers; a function records its own references."""
    assert f.percent_of('/702.VNom', '/702.VOffset').references == {'702.VNom', '702.VOffset'}
    assert f.from_percent_of('/WMax').references == {'WMax'}
    assert f.plus('/HzNom').references == {'HzNom'} and f.minus('/HzNom').references == {'HzNom'}
    assert f.percent_of(100).references == frozenset()
    assert f.minus(f.first_nonzero_of('/VNom', '/VNomRtg', 240)).references == frozenset()   # the inner call has them
