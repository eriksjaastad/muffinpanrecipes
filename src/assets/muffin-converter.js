/*
 * Loaf-to-muffin converter for /muffin-converter.
 *
 * Pure calculation first (convertLoafToMuffins) so tests/js can exercise it
 * with Node's built-in test runner. The DOM wiring at the bottom runs only in
 * a browser. Every constant below is a planning estimate, not a tested result;
 * the page says so. Change them here, not in the page.
 */
(function () {
  'use strict';

  var CUBIC_INCHES_PER_CUP = 14.4375; // 236.588 mL / 16.387 mL per in^3
  var LOAF_FILL_FRACTION = 2 / 3; // share of a loaf pan that quick-bread batter fills
  var OVEN_F_RANGE = [200, 500];
  var LOWER_BY_F = 25; // suggested drop when muffin tops brown before the centers set

  var STANDARD = {
    label: 'Standard',
    batterPerCupCups: 1 / 3, // ~2/3 of an assumed 1/2-cup cup
    batterPerCupLabel: '1/3 cup',
    bakeFractionLow: 0.3,
    bakeFractionHigh: 0.4
  };
  var MINI = {
    label: 'Mini',
    batterPerCupCups: 1 / 6, // ~2/3 of an assumed 1/4-cup cup
    batterPerCupLabel: '1/6 cup',
    bakeFractionLow: 0.2,
    bakeFractionHigh: 0.3
  };

  function isPositiveNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) && value > 0;
  }

  function muffinsFor(size, loafBatterCups, loafMinutes) {
    var count = Math.floor(loafBatterCups / size.batterPerCupCups);
    return {
      label: size.label,
      yieldCount: count,
      batterPerCupLabel: size.batterPerCupLabel,
      checkAtMinutes: Math.round(size.bakeFractionLow * loafMinutes),
      bakeMinutesHigh: Math.round(size.bakeFractionHigh * loafMinutes)
    };
  }

  /**
   * @param {{lengthIn:number, widthIn:number, depthIn:number, ovenF:number, loafMinutes:number}} input
   * @returns {{ok:true, loafBatterCups:number, ovenF:number, lowerOvenF:number,
   *            standard:object, mini:object} | {ok:false, error:string}}
   */
  function convertLoafToMuffins(input) {
    var dims = [input && input.lengthIn, input && input.widthIn, input && input.depthIn];
    if (!dims.every(isPositiveNumber)) {
      return { ok: false, error: 'Enter a length, width and depth greater than zero for the loaf pan.' };
    }
    if (!isPositiveNumber(input.loafMinutes)) {
      return { ok: false, error: 'Enter the loaf bake time in minutes.' };
    }
    if (!Number.isFinite(input.ovenF) || input.ovenF < OVEN_F_RANGE[0] || input.ovenF > OVEN_F_RANGE[1]) {
      return { ok: false, error: 'Enter the loaf oven temperature in °F (' + OVEN_F_RANGE[0] + '–' + OVEN_F_RANGE[1] + ').' };
    }

    var loafBatterCups = (dims[0] * dims[1] * dims[2] * LOAF_FILL_FRACTION) / CUBIC_INCHES_PER_CUP;
    return {
      ok: true,
      loafBatterCups: loafBatterCups,
      ovenF: input.ovenF,
      lowerOvenF: input.ovenF - LOWER_BY_F,
      standard: muffinsFor(STANDARD, loafBatterCups, input.loafMinutes),
      mini: muffinsFor(MINI, loafBatterCups, input.loafMinutes)
    };
  }

  var api = { convertLoafToMuffins: convertLoafToMuffins };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', function () {
      var form = document.getElementById('converter-form');
      var error = document.getElementById('converter-error');
      var results = document.getElementById('converter-results');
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
        if (!result.ok) {
          error.textContent = result.error;
          results.hidden = true;
          return;
        }
        error.textContent = '';
        renderResults(result);
        results.hidden = false;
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
