import json
from pathlib import Path
import shutil
import subprocess

import pytest


NODE = shutil.which('node')
STATISTICS_JS = Path(__file__).resolve().parents[2] / 'indexcal' / 'static' / 'statistics.js'
pytestmark = pytest.mark.skipif(NODE is None, reason='Node.js is required for JavaScript statistics tests')


def run_statistics(body, payload=None):
    source = f"""
const stats = require(process.argv[1]);
const input = JSON.parse(process.argv[2]);
const result = (() => {{
{body}
}})();
process.stdout.write(JSON.stringify(result));
"""
    completed = subprocess.run(
        [NODE, '-e', source, str(STATISTICS_JS), json.dumps(payload)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(completed.stdout)


def test_commonjs_export_and_global_api_match():
    result = run_statistics("""
return {
  sameObject: stats === globalThis.IndexCalStats,
  metrics: stats.METRICS,
  functions: ['finiteNumber', 'summarize', 'group', 'regression', 'lod']
    .map(name => [name, typeof stats[name]]),
};
""")

    assert result == {
        'sameObject': True,
        'metrics': ['index_original', 'index_k_adjusted', 'index_soft_k', 'index_t50', 'index_auc'],
        'functions': [
            ['finiteNumber', 'function'],
            ['summarize', 'function'],
            ['group', 'function'],
            ['regression', 'function'],
            ['lod', 'function'],
        ],
    }


def test_group_calculates_all_five_metric_summaries_with_sample_sd_and_cv():
    rows = [
        {'concentration': 0, 'index_original': 1, 'index_t50': 2, 'index_auc': 4, 'index_k_adjusted': 3, 'index_soft_k': 4},
        {'concentration': 0, 'index_original': 3, 'index_t50': 4, 'index_auc': 8, 'index_k_adjusted': 5, 'index_soft_k': None},
    ]
    grouped = run_statistics('return stats.group(input);', rows)

    assert len(grouped) == 1
    assert grouped[0]['concentration'] == 0
    assert grouped[0]['n'] == 2
    assert set(grouped[0]['metrics']) == {'index_original', 'index_k_adjusted', 'index_soft_k', 'index_t50', 'index_auc'}
    assert grouped[0]['metrics']['index_k_adjusted']['mean'] == pytest.approx(4)
    assert grouped[0]['metrics']['index_k_adjusted']['sd'] == pytest.approx(2 ** 0.5)
    assert grouped[0]['metrics']['index_soft_k'] == {'n': 1, 'mean': 4, 'sd': None, 'cv': None}

    original = grouped[0]['metrics']['index_original']
    assert original['n'] == 2
    assert original['mean'] == pytest.approx(2)
    assert original['sd'] == pytest.approx(2 ** 0.5)
    assert original['cv'] == pytest.approx(100 * (2 ** 0.5) / 2)

    t50 = grouped[0]['metrics']['index_t50']
    assert t50['n'] == 2
    assert t50['mean'] == pytest.approx(3)
    assert t50['sd'] == pytest.approx(2 ** 0.5)
    assert t50['cv'] == pytest.approx(100 * (2 ** 0.5) / 3)

    auc = grouped[0]['metrics']['index_auc']
    assert auc['n'] == 2
    assert auc['mean'] == pytest.approx(6)
    assert auc['sd'] == pytest.approx(8 ** 0.5)
    assert auc['cv'] == pytest.approx(100 * (8 ** 0.5) / 6)


def test_group_uses_only_finite_number_concentrations_and_keeps_unknowns_separate():
    result = run_statistics("""
const rows = [
  {filename: 'zero-a', concentration: 0, index_original: 1},
  {filename: 'zero-b', concentration: -0, index_original: 2},
  {filename: 'one', concentration: 1, index_original: 3},
  {filename: 'string', concentration: '1', index_original: 4},
  {filename: 'null', concentration: null, index_original: 5},
  {filename: 'nan', concentration: NaN, index_original: 6},
  {filename: 'infinity', concentration: Infinity, index_original: 7},
];
return stats.group(rows).map(group => ({
  concentration: group.concentration,
  n: group.n,
  filenames: group.rows.map(row => row.filename),
}));
""")

    assert result[:2] == [
        {'concentration': 0, 'n': 2, 'filenames': ['zero-a', 'zero-b']},
        {'concentration': 1, 'n': 1, 'filenames': ['one']},
    ]
    assert len(result) == 6
    assert all(group['concentration'] is None and group['n'] == 1 for group in result[2:])
    assert [group['filenames'][0] for group in result[2:]] == [
        'string', 'null', 'nan', 'infinity',
    ]


def test_summarize_numeric_edge_conditions():
    result = run_statistics("""
return {
  empty: stats.summarize([NaN, Infinity, -Infinity, null, '1']),
  singleton: stats.summarize([4]),
  zeroMean: stats.summarize([-1, 1]),
  negativeMean: stats.summarize([-1, -3]),
  zeroSpread: stats.summarize([2, 2, 2]),
  overflow: stats.summarize([Number.MAX_VALUE, -Number.MAX_VALUE]),
};
""")

    assert result['empty'] == {'n': 0, 'mean': None, 'sd': None, 'cv': None}
    assert result['singleton'] == {'n': 1, 'mean': 4, 'sd': None, 'cv': None}

    assert result['zeroMean']['n'] == 2
    assert result['zeroMean']['mean'] == 0
    assert result['zeroMean']['sd'] == pytest.approx(2 ** 0.5)
    assert result['zeroMean']['cv'] is None

    assert result['negativeMean']['n'] == 2
    assert result['negativeMean']['mean'] == -2
    assert result['negativeMean']['sd'] == pytest.approx(2 ** 0.5)
    assert result['negativeMean']['cv'] is None

    assert result['zeroSpread'] == {'n': 3, 'mean': 2, 'sd': 0, 'cv': 0}
    assert result['overflow'] == {'n': 2, 'mean': None, 'sd': None, 'cv': None}


def test_regression_is_unweighted_across_group_means_for_all_three_metrics():
    rows = [
        {'concentration': 0, 'index_original': 1, 'index_t50': 2, 'index_auc': 7},
        {'concentration': 1, 'index_original': 1, 'index_t50': 3, 'index_auc': 7},
        {'concentration': 1, 'index_original': 2, 'index_t50': 4, 'index_auc': 7},
        {'concentration': 1, 'index_original': 3, 'index_t50': 5, 'index_auc': 7},
        {'concentration': 2, 'index_original': 4, 'index_t50': 5, 'index_auc': 7},
        {'concentration': 2, 'index_original': 6, 'index_t50': 7, 'index_auc': 7},
    ]
    result = run_statistics("""
const grouped = stats.group(input);
return Object.fromEntries(stats.METRICS.map(metric => [metric, stats.regression(grouped, metric)]));
""", rows)

    for metric in ('index_original', 'index_t50', 'index_auc'):
        assert set(result[metric]) == {'slope', 'intercept', 'r2', 'n', 'levels'}
        assert result[metric]['n'] == 6
        assert result[metric]['levels'] == 3

    assert result['index_original']['slope'] == pytest.approx(2)
    assert result['index_original']['intercept'] == pytest.approx(2 / 3)
    assert result['index_original']['r2'] == pytest.approx(12 / 13)

    assert result['index_t50']['slope'] == pytest.approx(2)
    assert result['index_t50']['intercept'] == pytest.approx(2)
    assert result['index_t50']['r2'] == pytest.approx(1)

    assert result['index_auc']['slope'] == pytest.approx(0)
    assert result['index_auc']['intercept'] == pytest.approx(7)
    assert result['index_auc']['r2'] is None


def test_regression_requires_three_distinct_levels_and_ignores_unknown_concentration():
    rows = [
        {'concentration': 0, 'index_original': 1},
        {'concentration': 1, 'index_original': 2},
        {'concentration': None, 'index_original': 100},
        {'concentration': '2', 'index_original': 200},
    ]
    result = run_statistics("""
return stats.regression(stats.group(input), 'index_original');
""", rows)

    assert result == {'slope': None, 'intercept': None, 'r2': None, 'n': 2, 'levels': 2}


def test_lod_uses_all_selected_numeric_zero_negative_controls():
    rows = [
        {'concentration': 0, 'index_original': 1},
        {'concentration': 0, 'index_original': 2},
        {'concentration': 0, 'index_original': 3},
        {'concentration': 0, 'index_original': 2},
        {'concentration': '0', 'index_original': 100},
        {'concentration': 1, 'index_original': 3},
        {'concentration': 1, 'index_original': 4},
        {'concentration': 1, 'index_original': 5},
        {'concentration': 2, 'index_original': 5},
        {'concentration': 2, 'index_original': 6},
        {'concentration': 2, 'index_original': 7},
    ]
    result = run_statistics("""
const regression = stats.regression(stats.group(input), 'index_original');
return {regression, lod: stats.lod(input, 'index_original', regression)};
""", rows)

    assert result['regression']['slope'] == pytest.approx(2)
    assert result['lod']['value'] == pytest.approx(3.3 * (2/3)**0.5 / 2)
    assert result['lod']['negativeN'] == 4
    assert result['lod']['negativeSd'] == pytest.approx((2/3)**0.5)
    assert result['lod']['threshold'] == pytest.approx(2 + 3.3 * (2/3)**0.5)
    assert result['lod']['factor'] == pytest.approx(3.3)


def test_lod_is_unavailable_without_repeats_variation_or_positive_slope():
    result = run_statistics("""
const twoBlanks = [
  {concentration: 0, index_t50: 1},
  {concentration: 0, index_t50: 2},
];
const flatBlanks = [
  {concentration: 0, index_t50: 1},
  {concentration: 0, index_t50: 1},
  {concentration: 0, index_t50: 1},
];
return {
  repeats: stats.lod(twoBlanks, 'index_t50', {slope: 1, intercept: 1, levels: 3}),
  variation: stats.lod(flatBlanks, 'index_t50', {slope: 1, intercept: 1, levels: 3}),
  negative: stats.lod(flatBlanks.concat(twoBlanks), 'index_t50', {slope: -1, intercept: 1, levels: 3}),
  levels: stats.lod(flatBlanks.concat(twoBlanks), 'index_t50', {slope: 1, intercept: 1, levels: 2}),
  nonpositive: stats.lod(flatBlanks.concat(twoBlanks), 'index_t50', {slope: 1, intercept: 10, levels: 3}),
};
""")

    assert result == {'repeats': None, 'variation': None, 'negative': None, 'levels': None, 'nonpositive': None}


def test_lod_accounts_for_difference_between_negative_mean_and_intercept():
    result = run_statistics("""
const rows = [1,2,3].map(index_t50=>({concentration:0,index_t50}));
return stats.lod(rows, 'index_t50', {slope: 2, intercept: 2.5, levels: 3});
""")
    assert result['threshold'] == pytest.approx(5.3)
    assert result['value'] == pytest.approx((5.3-2.5)/2)
