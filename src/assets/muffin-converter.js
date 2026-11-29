/*
 * Loaf-to-muffin converter for /muffin-converter.
 *
 * Pure calculation first (convertLoafToMuffins) so tests/js can exercise it
 * with Node's built-in test runner. The DOM wiring at the bottom runs only in
 * a browser. Every constant below is a planning estimate, not a tested result;
 * the page says so. Change them here, not in the page, and keep the HTML
 * min/max attributes in step with LIMITS.
 */
(function () {
  'use strict';

  var CUBIC_INCHES_PER_CUP = 14.4375; // 236.588 mL / 16.387 mL per in^3
  var LOAF_FILL_FRACTION = 2 / 3; // share of a loaf pan that quick-bread batter fills
  var LOWER_BY_F = 25; // suggested drop when muffin tops brown before the centers set

  // Accepted inputs (inclusive). Pans outside these are not loaf pans, loaf
  // bakes outside these do not map onto a muffin bake, and the oven floor keeps
  // the lower fallback (oven minus LOWER_BY_F) at or above 200 F.
  var LIMITS = {
    lengthIn: { id: 'pan-length', label: 'Loaf pan length', range: [5, 12], unit: 'in' },
    widthIn: { id: 'pan-width', label: 'Loaf pan width', range: [2, 6], unit: 'in' },
    depthIn: { id: 'pan-depth', label: 'Loaf pan depth', range: [1, 4], unit: 'in' },
    ovenF: { id: 'loaf-oven', label: 'Loaf oven temperature', range: [250, 450], unit: '°F' },
    loafMinutes: { id: 'loaf-minutes', label: 'Loaf bake time', range: [30, 120], unit: 'minutes' }
  };

  // Ceilings stop a long loaf bake from producing a multi-dozen-minute muffin
  // window. Each sits above the 60-minute loaf output, so the default is
  // unchanged, and the check ceiling stays below the bake ceiling.
  var STANDARD = {
    label: 'Standard',
    batterPerCupCups: 1 / 3, // ~2/3 of an assumed 1/2-cup cup
    batterPerCupLabel: '1/3 cup',
    bakeFractionLow: 0.3,
    bakeFractionHigh: 0.4,
    checkAtMaxMinutes: 20, // standard muffins usually set in 18-25 min
    bakeMinutesMax: 25
  };
  var MINI = {
    label: 'Mini',
    batterPerCupCups: 1 / 12, // 1 1/3 tbsp: two-thirds fill of an assumed ~2 tbsp mini well
    batterPerCupLabel: '1 1/3 tbsp (1/12 cup)',
    bakeFractionLow: 0.2,
    bakeFractionHigh: 0.3,
    checkAtMaxMinutes: 12, // mini muffins usually set in 10-15 min
    bakeMinutesMax: 18
  };

  function isInRange(value, range) {
    return typeof value === 'number' && Number.isFinite(value) && value >= range[0] && value <= range[1];
  }

  function muffinsFor(size, loafBatterCups, loafMinutes) {
    var count = Math.floor(loafBatterCups / size.batterPerCupCups);
    return {
      label: size.label,
      yieldCount: count,
      batterPerCupLabel: size.batterPerCupLabel,
      checkAtMinutes: Math.min(Math.round(size.bakeFractionLow * loafMinutes), size.checkAtMaxMinutes),
      bakeMinutesHigh: Math.min(Math.round(size.bakeFractionHigh * loafMinutes), size.bakeMinutesMax)
    };
  }

  /**
   * @param {{lengthIn:number, widthIn:number, depthIn:number, ovenF:number, loafMinutes:number}} input
   * @returns {{ok:true, loafBatterCups:number, ovenF:number, lowerOvenF:number,
   *            standard:object, mini:object} | {ok:false, field:string, error:string}}
   */
  function convertLoafToMuffins(input) {
    var keys = Object.keys(LIMITS);
    for (var i = 0; i < keys.length; i++) {
      var limit = LIMITS[keys[i]];
      if (!isInRange(input && input[keys[i]], limit.range)) {
        return {
          ok: false,
          field: limit.id,
          error: limit.label + ' must be ' + limit.range[0] + '–' + limit.range[1] + ' ' + limit.unit + '.'
        };
      }
    }

    var loafBatterCups = (input.lengthIn * input.widthIn * input.depthIn * LOAF_FILL_FRACTION) / CUBIC_INCHES_PER_CUP;
    return {
      ok: true,
      loafBatterCups: loafBatterCups,
      ovenF: input.ovenF,
      lowerOvenF: input.ovenF - LOWER_BY_F,
      standard: muffinsFor(STANDARD, loafBatterCups, input.loafMinutes),
      mini: muffinsFor(MINI, loafBatterCups, input.loafMinutes)
    };
  }

  var api = { convertLoafToMuffins: convertLoafToMuffins, LIMITS: LIMITS };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }

  if (typeof window !== 'undefined') {
    window.MuffinConverter = api;
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', function () {
      var form = document.getElementById('converter-form');
      var error = document.getElementById('converter-error');
      var results = document.getElementById('converter-results');
      var resultsHeading = document.getElementById('results-heading');
      if (!form) return;

      function field(id) {
        return Number(document.getElementById(id).value);
      }

      form.addEventListener('submit', function (event) {
        event.preventDefault();
        var result = convertLoafToMuffins({
          lengthIn: field('pan-length'),
          widthIn: field('pan-width'),
          depthIn: field('pan-depth'),
          ovenF: field('loaf-oven'),
          loafMinutes: field('loaf-minutes')
        });
        form.querySelectorAll('[aria-invalid]').forEach(function (el) {
          el.removeAttribute('aria-invalid');
        });
        if (!result.ok) {
          error.textContent = result.error;
          document.getElementById(result.field).setAttribute('aria-invalid', 'true');
          results.hidden = true;
          return;
        }
        error.textContent = '';
        renderResults(result);
        results.hidden = false;
        resultsHeading.focus();
      });

      function setCell(id, text) {
        document.getElementById(id).textContent = text;
      }

      function renderResults(result) {
        setCell('loaf-cups', result.loafBatterCups.toFixed(1) + ' cups');
        [['standard', result.standard], ['mini', result.mini]].forEach(function (pair) {
          var key = pair[0];
          var size = pair[1];
          setCell(key + '-yield', 'About ' + size.yieldCount + ' muffins');
          setCell(key + '-batter', size.batterPerCupLabel);
          setCell(key + '-time', size.checkAtMinutes + '–' + size.bakeMinutesHigh + ' min');
          setCell(key + '-check', 'Start checking at ' + size.checkAtMinutes + ' min');
        });
        setCell('oven-main', 'Bake at ' + result.ovenF + '°F (same as the loaf)');
        setCell('oven-lower', 'If tops brown before the centers set, lower to ' + result.lowerOvenF + '°F');
      }
    });
  }
})();
