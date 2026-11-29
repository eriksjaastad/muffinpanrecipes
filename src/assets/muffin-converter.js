/*
 * Quick-bread-to-standard-muffin planner for /muffin-converter.
 *
 * The planner starts with the recipe's prepared batter volume instead of
 * guessing from pan dimensions. Its yield and bake schedule are planning
 * estimates; the pan's cavity size and the batter's doneness determine the
 * actual result.
 */
(function () {
  'use strict';

  var PORTION_CUPS = 1 / 3;
  var LIMITS = {
    batterCups: { id: 'batter-cups', label: 'Prepared batter', unit: 'cups' }
  };
  var OVEN_SCHEDULES = {
    350: { lowMinutes: 30, highMinutes: 30, timeLabel: 'about 30 minutes' },
    375: { lowMinutes: 23, highMinutes: 28, timeLabel: '23–28 minutes' },
    400: { lowMinutes: 20, highMinutes: 25, timeLabel: '20–25 minutes' }
  };
  var OVEN_OPTIONS = [350, 375, 400];

  function isPositiveNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) &&
      value > 0;
  }

  function isSupportedOven(value) {
    return OVEN_OPTIONS.indexOf(value) !== -1;
  }

  /**
   * @param {{batterCups:number, ovenF:number}} input
   * @returns {{ok:true, batterCups:number, ovenF:number, yieldCount:number,
   *            portionCups:number, portionLabel:string, bakeMinutesLow:number,
   *            bakeMinutesHigh:number, bakeTimeLabel:string} |
   *            {ok:false, field:string, error:string}}
   */
  function convertQuickBreadToMuffins(input) {
    var batterCups = input && input.batterCups;
    if (!isPositiveNumber(batterCups)) {
      return {
        ok: false,
        field: LIMITS.batterCups.id,
        error: LIMITS.batterCups.label + ' must be greater than 0 ' + LIMITS.batterCups.unit + '.'
      };
    }
    if (batterCups < PORTION_CUPS) {
      return {
        ok: false,
        field: LIMITS.batterCups.id,
        error: LIMITS.batterCups.label + ' must be at least 1/3 cup to plan one standard muffin.'
      };
    }
    if (!isSupportedOven(input && input.ovenF)) {
      return {
        ok: false,
        field: 'oven-temperature',
        error: 'Oven temperature must be 350, 375, or 400 °F.'
      };
    }

    var yieldCount = Math.floor((batterCups / PORTION_CUPS) + Number.EPSILON);
    if (!Number.isSafeInteger(yieldCount)) {
      return {
        ok: false,
        field: LIMITS.batterCups.id,
        error: LIMITS.batterCups.label + ' is too large to calculate safely.'
      };
    }

    var schedule = OVEN_SCHEDULES[input.ovenF];
    return {
      ok: true,
      batterCups: batterCups,
      ovenF: input.ovenF,
      yieldCount: Math.max(1, yieldCount),
      portionCups: PORTION_CUPS,
      portionLabel: 'about 1/3 cup per well',
      bakeMinutesLow: schedule.lowMinutes,
      bakeMinutesHigh: schedule.highMinutes,
      bakeTimeLabel: schedule.timeLabel
    };
  }

  var api = {
    convertQuickBreadToMuffins: convertQuickBreadToMuffins,
    LIMITS: LIMITS,
    OVEN_OPTIONS: OVEN_OPTIONS
  };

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

      form.addEventListener('submit', function (event) {
        event.preventDefault();
        var result = convertQuickBreadToMuffins({
          batterCups: Number(document.getElementById('batter-cups').value),
          ovenF: Number(document.getElementById('oven-temperature').value)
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
        setCell('batter-cups-result', result.batterCups.toFixed(2).replace(/\.00$/, '') + ' cups');
        setCell('standard-yield', 'About ' + result.yieldCount + ' standard muffins');
        setCell('standard-batter', result.portionLabel);
        setCell('standard-time', result.bakeTimeLabel);
        setCell('standard-check', 'Start checking at ' + result.bakeMinutesLow + ' min');
        setCell('oven-main', 'Bake at ' + result.ovenF + '°F');
      }
    });
  }
})();
