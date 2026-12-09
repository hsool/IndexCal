(function (root) {
  'use strict';

  const METRICS = Object.freeze([
    'index_original',
    'index_k_adjusted',
    'index_soft_k',
    'index_t50',
    'index_auc',
  ]);

  function finiteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }

  function summarize(values) {
    let n = 0;
    let mean = 0;
    let m2 = 0;

    for (const value of values || []) {
      if (!finiteNumber(value)) continue;
      n += 1;
      const delta = value - mean;
      mean += delta / n;
      m2 += delta * (value - mean);
    }

    if (n === 0 || !finiteNumber(mean)) {
      return {n, mean: null, sd: null, cv: null};
    }

    let sd = null;
    if (n > 1) {
      const variance = m2 / (n - 1);
      if (finiteNumber(variance) && variance >= 0) {
        const candidate = Math.sqrt(variance);
        sd = finiteNumber(candidate) ? candidate : null;
      }
    }

    let cv = null;
    if (n > 1 && mean > 0 && sd !== null) {
      const candidate = 100 * sd / mean;
      cv = finiteNumber(candidate) ? candidate : null;
    }

    return {n, mean, sd, cv};
  }

  function metricSummaries(rows) {
    const metrics = {};
    for (const metric of METRICS) {
      metrics[metric] = summarize(rows.map(row => row && row[metric]));
    }
    return metrics;
  }

  function group(rows) {
    const byConcentration = new Map();
    const unknown = [];

    for (const [index, candidate] of (Array.isArray(rows) ? rows : []).entries()) {
      const row = candidate && typeof candidate === 'object' ? candidate : {};
      if (finiteNumber(row.concentration)) {
        if (!byConcentration.has(row.concentration)) byConcentration.set(row.concentration, []);
        byConcentration.get(row.concentration).push(row);
      } else {
        unknown.push({index, row});
      }
    }

    const knownGroups = Array.from(byConcentration.entries())
      .sort((left, right) => left[0] - right[0])
      .map(([concentration, groupedRows]) => ({
        key: `concentration:${concentration}`,
        concentration,
        label: String(concentration),
        rows: groupedRows,
        n: groupedRows.length,
        metrics: metricSummaries(groupedRows),
      }));

    const unknownGroups = unknown.map(({index, row}, unknownIndex) => {
      const name = row.filename || row.source_id || row.item_id;
      return {
        key: `unknown:${index}`,
        concentration: null,
        label: name === undefined || name === null || name === ''
          ? `미입력 ${unknownIndex + 1}`
          : `미입력 · ${String(name)}`,
        rows: [row],
        n: 1,
        metrics: metricSummaries([row]),
      };
    });

    return knownGroups.concat(unknownGroups);
  }

  function regression(groups, metric) {
    const result = {slope: null, intercept: null, r2: null, n: 0, levels: 0};
    if (!METRICS.includes(metric)) return result;

    const points = [];
    const seen = new Set();
    for (const candidate of Array.isArray(groups) ? groups : []) {
      const summary = candidate && candidate.metrics && candidate.metrics[metric];
      const concentration = candidate && candidate.concentration;
      if (!finiteNumber(concentration) || !summary || !finiteNumber(summary.mean)) continue;
      if (seen.has(concentration)) continue;
      seen.add(concentration);
      points.push({x: concentration, y: summary.mean, n: summary.n});
    }

    result.levels = points.length;
    result.n = points.reduce((total, point) => total + (Number.isInteger(point.n) && point.n > 0 ? point.n : 0), 0);
    if (points.length < 3) return result;

    const xMean = summarize(points.map(point => point.x)).mean;
    const yMean = summarize(points.map(point => point.y)).mean;
    if (!finiteNumber(xMean) || !finiteNumber(yMean)) return result;

    let xx = 0;
    let xy = 0;
    let total = 0;
    for (const point of points) {
      const xDelta = point.x - xMean;
      const yDelta = point.y - yMean;
      xx += xDelta * xDelta;
      xy += xDelta * yDelta;
      total += yDelta * yDelta;
    }
    if (!(xx > 0) || !finiteNumber(xx) || !finiteNumber(xy)) return result;

    const slope = xy / xx;
    const intercept = yMean - slope * xMean;
    if (!finiteNumber(slope) || !finiteNumber(intercept)) return result;
    result.slope = slope;
    result.intercept = intercept;

    if (total > 0 && finiteNumber(total)) {
      let residual = 0;
      for (const point of points) {
        const error = point.y - (slope * point.x + intercept);
        residual += error * error;
      }
      const r2 = 1 - residual / total;
      result.r2 = finiteNumber(r2) ? r2 : null;
    }

    return result;
  }

  function lod(rows, metric, regressionResult) {
    if (!METRICS.includes(metric)) return null;
    const slope = regressionResult && regressionResult.slope;
    const intercept = regressionResult && regressionResult.intercept;
    const levels = regressionResult && regressionResult.levels;
    if (!finiteNumber(slope) || slope <= 0 || !finiteNumber(intercept) || !Number.isInteger(levels) || levels < 3) return null;

    const negativeValues = (Array.isArray(rows) ? rows : [])
      .filter(row => row && row.concentration === 0)
      .map(row => row[metric]);
    const negative = summarize(negativeValues);
    if (negative.n < 3 || !finiteNumber(negative.sd) || negative.sd <= 0) return null;

    const factor = 3.3;
    const threshold = negative.mean + factor * negative.sd;
    const value = (threshold - intercept) / slope;
    if (!finiteNumber(value) || value <= 0 || !finiteNumber(threshold)) return null;
    return {value, negativeN: negative.n, negativeMean: negative.mean, negativeSd: negative.sd, threshold, factor};
  }

  const api = Object.freeze({METRICS, finiteNumber, summarize, group, regression, lod});
  root.IndexCalStats = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
}(typeof globalThis === 'undefined' ? this : globalThis));
