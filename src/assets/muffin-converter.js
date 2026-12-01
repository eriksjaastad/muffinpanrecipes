/*
 * Muffin-pan portion planner for /muffin-converter.
 *
 * Source volume, muffin-cup capacity, and cup count stay independent. Pan
 * presets are nominal orientation only; a measured cup and measured prepared
 * mixture are the most accurate inputs.
 */
(function () {
  'use strict';

  var PAN_CAPACITIES = {
    mini: 0.125,
    standard: 0.5,
    jumbo: 1,
    deep: 0.75,
    muffinTop: 0.1875
  };
  var SOURCE_PAN_CAPACITIES = {
    loaf85: 6,
    loaf9: 8,
    square8: 8,
    square9: 10,
    rectangle913: 14.5
  };
  var DEFAULT_CAVITY_COUNTS = {
    mini: 24,
    standard: 12,
    jumbo: 6,
    deep: 6,
    muffinTop: 6
  };
  var QUICK_BREAD_SCHEDULES = {
    350: { range: 'about 30 minutes', firstCheck: 30 },
    375: { range: '23–28 minutes', firstCheck: 23 },
    400: { range: '20–25 minutes', firstCheck: 20 }
  };
  var FAMILIES = ['meat', 'quickBread', 'generic'];
  var PAN_PRESETS = ['mini', 'standard', 'jumbo', 'deep', 'muffinTop', 'custom'];
  var MAX_MIXTURE_CUPS = 1000;
  var MAX_WELL_CAPACITY_CUPS = 100;
  var MIN_PORTION_CUPS = 0.001;

  function isPositiveNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) && value > 0;
  }

  function parseCupAmount(value) {
    if (typeof value === 'number') return value;
    var text = String(value || '').trim();
    var mixed = text.match(/^(\d+(?:\.\d+)?)\s+(\d+)\s*\/\s*(\d+)$/);
    if (mixed) {
      var mixedDenominator = Number(mixed[3]);
      if (!mixedDenominator) return NaN;
      return Number(mixed[1]) + Number(mixed[2]) / mixedDenominator;
    }
    var fraction = text.match(/^(\d+)\s*\/\s*(\d+)$/);
    if (fraction) {
      var denominator = Number(fraction[2]);
      if (!denominator) return NaN;
      return Number(fraction[1]) / denominator;
    }
    return Number(text);
  }

  function formatCupAmount(cups) {
    var whole = Math.floor(cups);
    var remainder = cups - whole;
    var fractions = [
      [1 / 8, '⅛'], [1 / 6, '⅙'], [3 / 16, '3/16'], [1 / 4, '¼'],
      [1 / 3, '⅓'], [3 / 8, '⅜'], [1 / 2, '½'], [5 / 8, '⅝'],
      [2 / 3, '⅔'], [3 / 4, '¾'], [7 / 8, '⅞']
    ];
    var fractionText = '';
    for (var index = 0; index < fractions.length; index += 1) {
      if (Math.abs(remainder - fractions[index][0]) < 1e-12) {
        fractionText = fractions[index][1];
        break;
      }
    }
    var amount;
    var displayedCups;
    if (fractionText) {
      amount = (whole ? whole + ' ' : '') + fractionText;
      displayedCups = cups;
    } else {
      displayedCups = Number(cups.toFixed(4));
      amount = (Math.abs(displayedCups - cups) > 1e-12 ? 'about ' : '') + displayedCups.toString();
    }
    return amount + (displayedCups > 0 && displayedCups <= 1 ? ' cup' : ' cups');
  }

  function invalid(field, message) {
    return { ok: false, field: field, error: message };
  }

  function decimalRatio(value) {
    var parts = value.toString().toLowerCase().split('e');
    var coefficient = parts[0];
    var exponent = parts.length === 2 ? Number(parts[1]) : 0;
    var decimalAt = coefficient.indexOf('.');
    var fractionLength = decimalAt === -1 ? 0 : coefficient.length - decimalAt - 1;
    var digits = coefficient.replace('.', '');
    var scale = fractionLength - exponent;
    if (scale >= 0) return { numerator: BigInt(digits), denominator: 10n ** BigInt(scale) };
    return { numerator: BigInt(digits) * (10n ** BigInt(-scale)), denominator: 1n };
  }

  function defaultPortionCups(family, panPreset, capacityCups) {
    if (family === 'meat') {
      // Reviewed meatloaf-muffin recipes portion the raw mixture to the top of
      // the muffin cup. Keep this editable because real cups vary by manufacturer.
      return capacityCups;
    }
    if (family === 'quickBread') {
      var quickBreadPortions = {
        mini: 0.078125,
        standard: 1 / 3,
        jumbo: 0.5
      };
      if (quickBreadPortions[panPreset]) return quickBreadPortions[panPreset];
    }
    return capacityCups * 0.75;
  }

  function guidanceFor(input) {
    if (input.family === 'meat') {
      var poultry = input.meatType === 'poultryOnly' || input.meatType === 'mixedPoultry';
      var firstCheck = null;
      if (input.panPreset === 'mini') {
        firstCheck = 'Published one-ounce mini meatloaves suggest a first check at 15–20 minutes in a 350–375°F oven.';
      } else if (input.panPreset === 'standard') {
        firstCheck = 'Published meatloaf recipes made in standard muffin cups suggest a first check at 25–35 minutes in a 350–375°F oven.';
      }
      return {
        firstCheck: firstCheck,
        noTime: firstCheck ? null : 'No published first-check range is supplied for this pan format. Follow the original recipe and check temperature early.',
        endpoint: 'Cook to ' + (poultry ? '165°F' : '160°F') + ' in the center, measured with a food thermometer. Color is not a safe doneness test.',
        caveat: 'Use the original recipe’s oven temperature; this planner does not infer one from pan size.'
      };
    }
    if (input.family === 'quickBread') {
      var schedule = input.panPreset === 'standard' && QUICK_BREAD_SCHEDULES[input.ovenF];
      return {
        firstCheck: schedule ? 'Published quick-bread guidance for standard muffin cups at ' + input.ovenF + '°F is ' + schedule.range + '; start checking at ' + schedule.firstCheck + ' minutes.' : null,
        noTime: schedule ? null : 'Baking is required. This calculator does not supply a quick-bread time for this pan format because the reviewed schedules support standard muffin cups only. Use the original recipe’s oven temperature and check doneness early.',
        endpoint: 'Check the center with a toothpick: it should come out clean or with a few moist crumbs and no wet batter.',
        caveat: 'Changing pan format does not change the recipe’s leavening, sugar, fat, or egg. Those ratios can change dome, sink, dryness, and crumb, so use recipe-specific judgment.'
      };
    }
    return {
      firstCheck: null,
      noTime: 'No cooking time is estimated for a generic prepared mixture. Follow its recipe and use an ingredient-appropriate safe endpoint.',
      endpoint: null,
      caveat: 'Portion math uses the raw prepared mixture only; it does not subtract an invented crust volume or predict cooking shrinkage.'
    };
  }

  /**
   * Plan complete portions and tray use from prepared mixture and usable fill.
   * @param {object} input normalized values from the planner form
   * @returns {object} a successful plan or a field-specific validation error
   */
  function planMuffinPortions(input) {
    if (!input || FAMILIES.indexOf(input.family) === -1) {
      return invalid('recipe-family', 'Choose a supported recipe family.');
    }

    var mixtureCups;
    var mixtureRatio;
    var estimatedSource = input.sourceMode === 'recipePan';
    if (estimatedSource) {
      if (!isPositiveNumber(input.sourcePanCapacityCups) || input.sourcePanCapacityCups < MIN_PORTION_CUPS || input.sourcePanCapacityCups > MAX_MIXTURE_CUPS) {
        return invalid('source-pan-capacity', 'Original pan brim capacity must be at least 0.001 and no more than 1,000 cups.');
      }
      if (!Number.isSafeInteger(input.sourceFillNumerator) ||
          !Number.isSafeInteger(input.sourceFillDenominator) ||
          input.sourceFillNumerator < 1 ||
          input.sourceFillDenominator < 1 ||
          input.sourceFillNumerator > input.sourceFillDenominator) {
        return invalid('source-fill', 'Original pan fill must be between 0 and full.');
      }
      var capacityRatio = decimalRatio(input.sourcePanCapacityCups);
      mixtureRatio = {
        numerator: capacityRatio.numerator * BigInt(input.sourceFillNumerator),
        denominator: capacityRatio.denominator * BigInt(input.sourceFillDenominator)
      };
      mixtureCups = Number(mixtureRatio.numerator) / Number(mixtureRatio.denominator);
    } else if (input.sourceMode === 'measured') {
      if (!isPositiveNumber(input.mixtureCups) || input.mixtureCups < MIN_PORTION_CUPS || input.mixtureCups > MAX_MIXTURE_CUPS) {
        return invalid('mixture-cups', 'Prepared mixture must be at least 0.001 and no more than 1,000 cups.');
      }
      mixtureCups = input.mixtureCups;
      mixtureRatio = decimalRatio(mixtureCups);
    } else {
      return invalid('source-mode', 'Choose how the prepared mixture amount is known.');
    }

    if (PAN_PRESETS.indexOf(input.panPreset) === -1) {
      return invalid('pan-preset', 'Choose a supported target pan format.');
    }
    if (!isPositiveNumber(input.panCapacityCups) || input.panCapacityCups < MIN_PORTION_CUPS || input.panCapacityCups > MAX_WELL_CAPACITY_CUPS) {
      return invalid('pan-capacity', 'Muffin-cup brim capacity must be at least 0.001 and no more than 100 cups.');
    }
    if (!isPositiveNumber(input.portionCups) || input.portionCups < MIN_PORTION_CUPS || input.portionCups > input.panCapacityCups) {
      return invalid('portion-cups', 'Amount in each muffin cup must be at least 0.001 cup and no more than the cup’s brim capacity.');
    }
    if (!Number.isSafeInteger(input.cavityCount) || input.cavityCount < 1 || input.cavityCount > 1000) {
      return invalid('cavity-count', 'Number of muffin cups must be a whole number from 1 to 1,000.');
    }
    if (input.family === 'meat' && ['noPoultry', 'poultryOnly', 'mixedPoultry'].indexOf(input.meatType) === -1) {
      return invalid('meat-type', 'Choose whether the mixture contains poultry.');
    }
    if (input.family === 'quickBread' && input.panPreset === 'standard' && !QUICK_BREAD_SCHEDULES[input.ovenF]) {
      return invalid('oven-temperature', 'Choose 350, 375, or 400°F for standard-cup quick bread.');
    }

    // Convert the normalized decimal form values to integer ratios before
    // division. This preserves exact ratios such as 16.08 / 0.67 without an
    // epsilon that could round a genuinely partial portion upward.
    var portionRatio = decimalRatio(input.portionCups);
    var dividend = mixtureRatio.numerator * portionRatio.denominator;
    var divisor = mixtureRatio.denominator * portionRatio.numerator;
    var completePortionsBig = dividend / divisor;
    if (completePortionsBig > BigInt(Number.MAX_SAFE_INTEGER)) {
      return invalid(estimatedSource ? 'source-pan-capacity' : 'mixture-cups', 'Prepared mixture is too large to calculate safely.');
    }
    var completePortions = Number(completePortionsBig);
    if (!Number.isSafeInteger(completePortions)) {
      return invalid(estimatedSource ? 'source-pan-capacity' : 'mixture-cups', 'Prepared mixture is too large to calculate safely.');
    }
    var remainderNumerator = dividend % divisor;
    var remainderDenominator = mixtureRatio.denominator * portionRatio.denominator;
    var remainderCups = Number(remainderNumerator) / Number(remainderDenominator);
    if (remainderCups <= Number.EPSILON * Math.max(1, mixtureCups) * 8) remainderCups = 0;

    return {
      ok: true,
      mixtureCups: mixtureCups,
      estimatedSource: estimatedSource,
      completePortions: completePortions,
      fullTrays: Math.floor(completePortions / input.cavityCount),
      partialTrayPortions: completePortions % input.cavityCount,
      remainderCups: remainderCups,
      portionCups: input.portionCups,
      panCapacityCups: input.panCapacityCups,
      cavityCount: input.cavityCount,
      guidance: guidanceFor(input)
    };
  }

  var api = {
    defaultPortionCups: defaultPortionCups,
    formatCupAmount: formatCupAmount,
    parseCupAmount: parseCupAmount,
    planMuffinPortions: planMuffinPortions,
    PAN_CAPACITIES: PAN_CAPACITIES,
    SOURCE_PAN_CAPACITIES: SOURCE_PAN_CAPACITIES,
    DEFAULT_CAVITY_COUNTS: DEFAULT_CAVITY_COUNTS
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (typeof window !== 'undefined') window.MuffinConverter = api;

  if (typeof document !== 'undefined') {
    document.addEventListener('DOMContentLoaded', function () {
      var form = document.getElementById('converter-form');
      if (!form) return;
      var error = document.getElementById('converter-error');
      var results = document.getElementById('converter-results');
      var resultsHeading = document.getElementById('results-heading');
      var cavityCountWasEdited = false;

      function value(id) {
        return document.getElementById(id).value;
      }

      function numberValue(id) {
        return Number(value(id));
      }

      function selectedCapacity(selectId, customId, presets) {
        var selected = value(selectId);
        return selected === 'custom' ? numberValue(customId) : presets[selected];
      }

      function setVisible(id, visible) {
        document.getElementById(id).hidden = !visible;
      }

      function syncForm(resetPortion) {
        var family = value('recipe-family');
        var panPreset = value('pan-preset');
        var sourceEstimate = value('source-mode') === 'recipePan';
        setVisible('measured-source-fields', !sourceEstimate);
        setVisible('recipe-pan-fields', sourceEstimate);
        setVisible('custom-source-pan-field', sourceEstimate && value('source-pan') === 'custom');
        setVisible('custom-pan-field', panPreset === 'custom');
        setVisible('custom-cavity-field', value('cavity-count-preset') === 'custom');
        setVisible('meat-fields', family === 'meat');
        setVisible('quick-bread-fields', family === 'quickBread' && panPreset === 'standard');
        if (resetPortion) {
          var capacity = selectedCapacity('pan-preset', 'pan-capacity', PAN_CAPACITIES);
          if (isPositiveNumber(capacity)) {
            var defaultAmount = defaultPortionCups(family, panPreset, capacity);
            document.getElementById('portion-cups').value = Math.abs(defaultAmount - 1 / 3) < 1e-12 ? '1/3' : Number(defaultAmount.toFixed(4));
          }
        }
      }

      ['source-mode', 'source-pan'].forEach(function (id) {
        document.getElementById(id).addEventListener('change', function () { syncForm(false); });
      });
      document.getElementById('cavity-count-preset').addEventListener('change', function () {
        cavityCountWasEdited = true;
        syncForm(false);
      });
      document.getElementById('recipe-family').addEventListener('change', function () { syncForm(true); });
      document.getElementById('pan-preset').addEventListener('change', function () {
        var panPreset = value('pan-preset');
        if (!cavityCountWasEdited && DEFAULT_CAVITY_COUNTS[panPreset]) {
          document.getElementById('cavity-count-preset').value = String(DEFAULT_CAVITY_COUNTS[panPreset]);
        }
        syncForm(true);
      });
      document.getElementById('pan-capacity').addEventListener('input', function () {
        if (value('pan-preset') === 'custom') syncForm(true);
      });
      form.addEventListener('submit', function (event) {
        event.preventDefault();
        var sourceMode = value('source-mode');
        var sourcePan = value('source-pan');
        var sourceFillParts = value('source-fill').split('/').map(Number);
        var panPreset = value('pan-preset');
        var cavityPreset = value('cavity-count-preset');
        var result = planMuffinPortions({
          family: value('recipe-family'),
          sourceMode: sourceMode,
          mixtureCups: numberValue('mixture-cups'),
          sourcePanCapacityCups: sourcePan === 'custom' ? numberValue('source-pan-capacity') : SOURCE_PAN_CAPACITIES[sourcePan],
          sourceFillNumerator: sourceFillParts[0],
          sourceFillDenominator: sourceFillParts[1],
          panPreset: panPreset,
          panCapacityCups: selectedCapacity('pan-preset', 'pan-capacity', PAN_CAPACITIES),
          portionCups: parseCupAmount(value('portion-cups')),
          cavityCount: cavityPreset === 'custom' ? numberValue('cavity-count') : Number(cavityPreset),
          meatType: value('meat-type'),
          ovenF: numberValue('oven-temperature')
        });
        form.querySelectorAll('[aria-invalid]').forEach(function (element) {
          element.removeAttribute('aria-invalid');
        });
        if (!result.ok) {
          error.textContent = result.error;
          document.getElementById(result.field).setAttribute('aria-invalid', 'true');
          results.hidden = true;
          return;
        }
        error.textContent = '';
        document.getElementById('mixture-result').textContent = (result.estimatedSource ? 'Estimated ' : 'Measured ') + formatCupAmount(result.mixtureCups);
        document.getElementById('complete-portions').textContent = String(result.completePortions);
        document.getElementById('full-trays').textContent = String(result.fullTrays);
        document.getElementById('partial-tray').textContent = result.partialTrayPortions ? result.partialTrayPortions + ' muffin cups in the final pan load' : 'None';
        document.getElementById('remainder').textContent = formatCupAmount(result.remainderCups);
        document.getElementById('portion-result').textContent = formatCupAmount(result.portionCups);
        document.getElementById('capacity-result').textContent = formatCupAmount(result.panCapacityCups) + ' nominal brim capacity';
        document.getElementById('first-check').textContent = result.guidance.firstCheck || result.guidance.noTime;
        document.getElementById('endpoint').textContent = result.guidance.endpoint || '';
        document.getElementById('guidance-caveat').textContent = result.guidance.caveat;
        results.hidden = false;
        resultsHeading.focus();
      });

      syncForm(true);
    });
  }
})();
