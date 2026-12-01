// Behavior tests for src/assets/muffin-converter.js. Run: node --test tests/js/
const test = require('node:test');
const assert = require('node:assert/strict');
const {
  defaultPortionCups,
  formatCupAmount,
  parseCupAmount,
  planMuffinPortions,
  PAN_CAPACITIES,
  SOURCE_PAN_CAPACITIES,
  DEFAULT_CAVITY_COUNTS,
} = require('../../src/assets/muffin-converter.js');

test('kitchen fractions parse and render without exposing calculator decimals', () => {
  assert.equal(parseCupAmount('1/3'), 1 / 3);
  assert.equal(parseCupAmount('1 1/2'), 1.5);
  assert.equal(parseCupAmount('0.4'), 0.4);
  assert.ok(Number.isNaN(parseCupAmount('one third')));
  assert.equal(formatCupAmount(1 / 3), '⅓ cup');
  assert.equal(formatCupAmount(0.5), '½ cup');
  assert.equal(formatCupAmount(1), '1 cup');
  assert.equal(formatCupAmount(1.0001), '1.0001 cups');
  assert.equal(formatCupAmount(14.5), '14 ½ cups');
  assert.equal(formatCupAmount(0.1), '0.1 cup');
  assert.equal(formatCupAmount(0.3333), '0.3333 cup');
  assert.equal(formatCupAmount(0.3334), '0.3334 cup');
  assert.equal(formatCupAmount(0.123456), 'about 0.1235 cup');
});

test('standard quick-bread defaults use the visible kitchen fraction', () => {
  assert.equal(defaultPortionCups('quickBread', 'standard', 0.5), 1 / 3);
});

const DEFAULT_INPUT = {
  family: 'quickBread',
  sourceMode: 'measured',
  mixtureCups: 4,
  panPreset: 'standard',
  panCapacityCups: 0.5,
  portionCups: 1 / 3,
  cavityCount: 12,
  ovenF: 350,
};

test('measured mixture produces complete portions, trays, and no rounded-up remainder', () => {
  const result = planMuffinPortions(DEFAULT_INPUT);
  assert.equal(result.ok, true);
  assert.equal(result.estimatedSource, false);
  assert.equal(result.completePortions, 12);
  assert.equal(result.fullTrays, 1);
  assert.equal(result.partialTrayPortions, 0);
  assert.equal(result.remainderCups, 0);
  assert.equal(result.portionCups, 1 / 3);
});

test('source-pan mode labels and calculates the explicit capacity times fill estimate', () => {
  const result = planMuffinPortions({
    ...DEFAULT_INPUT,
    sourceMode: 'recipePan',
    sourcePanCapacityCups: SOURCE_PAN_CAPACITIES.loaf85,
    sourceFillNumerator: 2,
    sourceFillDenominator: 3,
  });
  assert.equal(result.ok, true);
  assert.equal(result.estimatedSource, true);
  assert.equal(result.mixtureCups, 4);
  assert.equal(result.completePortions, 12);
});

test('partial tray and leftover volume use only complete portions', () => {
  const result = planMuffinPortions({
    ...DEFAULT_INPUT,
    mixtureCups: 4.6,
    portionCups: 0.5,
    cavityCount: 6,
  });
  assert.equal(result.completePortions, 9);
  assert.equal(result.fullTrays, 1);
  assert.equal(result.partialTrayPortions, 3);
  assert.ok(Math.abs(result.remainderCups - 0.1) < 1e-10);
});

test('source-pan estimates multiply exact decimal capacity by an exact fill fraction', () => {
  const threePortions = planMuffinPortions({
    ...DEFAULT_INPUT,
    sourceMode: 'recipePan',
    sourcePanCapacityCups: 0.58,
    sourceFillNumerator: 3,
    sourceFillDenominator: 4,
    portionCups: 0.145,
  });
  assert.equal(threePortions.mixtureCups, 0.435);
  assert.equal(threePortions.completePortions, 3);
  assert.equal(threePortions.remainderCups, 0);

  const twentyPortions = planMuffinPortions({
    ...DEFAULT_INPUT,
    sourceMode: 'recipePan',
    sourcePanCapacityCups: 0.03,
    sourceFillNumerator: 2,
    sourceFillDenominator: 3,
    portionCups: 0.001,
  });
  assert.equal(twentyPortions.completePortions, 20);
  assert.equal(twentyPortions.remainderCups, 0);
});

test('less than one portion honestly returns zero complete portions', () => {
  const result = planMuffinPortions({ ...DEFAULT_INPUT, mixtureCups: 0.2 });
  assert.equal(result.ok, true);
  assert.equal(result.completePortions, 0);
  assert.equal(result.fullTrays, 0);
  assert.equal(result.partialTrayPortions, 0);
  assert.equal(result.remainderCups, 0.2);
});

test('preset capacities and evidence-backed quick-bread portions stay distinct', () => {
  assert.deepEqual(PAN_CAPACITIES, {
    mini: 0.125,
    standard: 0.5,
    jumbo: 1,
    deep: 0.75,
    muffinTop: 0.1875,
  });
  assert.equal(defaultPortionCups('quickBread', 'mini', 0.125), 0.078125);
  assert.equal(defaultPortionCups('quickBread', 'standard', 0.5), 1 / 3);
  assert.equal(defaultPortionCups('quickBread', 'jumbo', 1), 0.5);
  assert.equal(defaultPortionCups('meat', 'standard', 0.5), 0.5);
  assert.equal(defaultPortionCups('generic', 'standard', 0.5), 0.375);
  assert.equal(SOURCE_PAN_CAPACITIES.rectangle913, 14.5);
  assert.deepEqual(DEFAULT_CAVITY_COUNTS, {
    mini: 24,
    standard: 12,
    jumbo: 6,
    deep: 6,
    muffinTop: 6,
  });
});

test('visible one-third default is the exact calculation operand', () => {
  const result = planMuffinPortions({
    ...DEFAULT_INPUT,
    mixtureCups: 33.33,
    portionCups: defaultPortionCups('quickBread', 'standard', 0.5),
  });
  assert.equal(result.ok, true);
  assert.equal(result.completePortions, 99);
  assert.ok(Math.abs(result.remainderCups - 0.33) < 1e-10);
});

test('meat guidance uses thermometer endpoints and only supported first-check formats', () => {
  const standardBeef = planMuffinPortions({
    ...DEFAULT_INPUT,
    family: 'meat',
    meatType: 'noPoultry',
  });
  assert.match(standardBeef.guidance.firstCheck, /25–35 minutes/);
  assert.match(standardBeef.guidance.endpoint, /160°F/);
  assert.match(standardBeef.guidance.endpoint, /thermometer/);
  assert.match(standardBeef.guidance.endpoint, /Color is not/);

  const miniPoultry = planMuffinPortions({
    ...DEFAULT_INPUT,
    family: 'meat',
    meatType: 'poultryOnly',
    panPreset: 'mini',
    panCapacityCups: 0.125,
    portionCups: 0.1,
  });
  assert.match(miniPoultry.guidance.firstCheck, /15–20 minutes/);
  assert.match(miniPoultry.guidance.endpoint, /165°F/);

  const mixedPoultry = planMuffinPortions({
    ...DEFAULT_INPUT,
    family: 'meat',
    meatType: 'mixedPoultry',
  });
  assert.match(mixedPoultry.guidance.endpoint, /165°F/);

  const jumbo = planMuffinPortions({
    ...DEFAULT_INPUT,
    family: 'meat',
    meatType: 'noPoultry',
    panPreset: 'jumbo',
    panCapacityCups: 1,
  });
  assert.equal(jumbo.guidance.firstCheck, null);
  assert.match(jumbo.guidance.noTime, /No published first-check range/);
});

test('quick-bread schedules stop at standard wells and retain chemistry and doneness caveats', () => {
  for (const [ovenF, text] of [[350, 'about 30 minutes'], [375, '23–28 minutes'], [400, '20–25 minutes']]) {
    const result = planMuffinPortions({ ...DEFAULT_INPUT, ovenF });
    assert.match(result.guidance.firstCheck, new RegExp(text));
    assert.match(result.guidance.endpoint, /few moist crumbs/);
    assert.match(result.guidance.caveat, /leavening, sugar, fat, or egg/);
  }
  const mini = planMuffinPortions({
    ...DEFAULT_INPUT,
    panPreset: 'mini',
    panCapacityCups: 0.125,
    portionCups: 0.078125,
  });
  assert.equal(mini.guidance.firstCheck, null);
  assert.match(mini.guidance.noTime, /^Baking is required\./);
  assert.match(mini.guidance.noTime, /reviewed schedules support standard muffin cups only/);
});

test('generic mixture gets portion math without an invented cooking time', () => {
  const result = planMuffinPortions({ ...DEFAULT_INPUT, family: 'generic' });
  assert.equal(result.ok, true);
  assert.equal(result.guidance.firstCheck, null);
  assert.match(result.guidance.noTime, /No cooking time is estimated/);
  assert.match(result.guidance.caveat, /does not subtract an invented crust volume/);
});

test('invalid capacity, portion, count, and source inputs identify their fields', () => {
  const cases = [
    [{ mixtureCups: 0 }, 'mixture-cups'],
    [{ mixtureCups: 0.0001 }, 'mixture-cups'],
    [{ portionCups: 0.6 }, 'portion-cups'],
    [{ cavityCount: 2.5 }, 'cavity-count'],
    [{ cavityCount: 1001 }, 'cavity-count'],
    [{ panCapacityCups: 0 }, 'pan-capacity'],
    [{ panCapacityCups: 0.0001, portionCups: 0.0001 }, 'pan-capacity'],
    [{ sourceMode: 'recipePan', sourcePanCapacityCups: 0, sourceFillNumerator: 1, sourceFillDenominator: 2 }, 'source-pan-capacity'],
    [{ sourceMode: 'recipePan', sourcePanCapacityCups: 0.0001, sourceFillNumerator: 1, sourceFillDenominator: 2 }, 'source-pan-capacity'],
    [{ sourceMode: 'recipePan', sourcePanCapacityCups: 6, sourceFillNumerator: 3, sourceFillDenominator: 2 }, 'source-fill'],
    [{ family: 'meat', meatType: '' }, 'meat-type'],
    [{ mixtureCups: 1000000000000000.5, portionCups: 1, panCapacityCups: 1 }, 'mixture-cups'],
  ];
  for (const [override, field] of cases) {
    const result = planMuffinPortions({ ...DEFAULT_INPUT, ...override });
    assert.equal(result.ok, false, JSON.stringify(override));
    assert.equal(result.field, field);
  }
});

test('accepted plans never allocate more mixture than supplied', () => {
  for (let hundredths = 1; hundredths <= 2000; hundredths += 1) {
    const mixtureCups = hundredths / 100;
    const result = planMuffinPortions({ ...DEFAULT_INPUT, mixtureCups });
    assert.equal(result.ok, true);
    assert.ok(result.completePortions * result.portionCups <= mixtureCups + 1e-10);
    assert.ok(result.remainderCups >= -1e-10);
    assert.ok(result.remainderCups < result.portionCups + 1e-10);
  }
});

test('decimal portion counts match an exact rational oracle', () => {
  const knownWholeRatios = [
    [1608, 67],
    [1640, 40],
  ];
  for (const [mixtureHundredths, portionHundredths] of knownWholeRatios) {
    const result = planMuffinPortions({
      ...DEFAULT_INPUT,
      mixtureCups: mixtureHundredths / 100,
      portionCups: portionHundredths / 100,
      panCapacityCups: 1,
    });
    assert.equal(result.completePortions, Math.floor(mixtureHundredths / portionHundredths));
    assert.equal(result.remainderCups, 0);
  }

  for (let mixtureHundredths = 1; mixtureHundredths <= 2000; mixtureHundredths += 7) {
    for (let portionHundredths = 1; portionHundredths <= 100; portionHundredths += 3) {
      const result = planMuffinPortions({
        ...DEFAULT_INPUT,
        mixtureCups: mixtureHundredths / 100,
        portionCups: portionHundredths / 100,
        panCapacityCups: 1,
      });
      const expectedPortions = Math.floor(mixtureHundredths / portionHundredths);
      const expectedRemainder = (mixtureHundredths % portionHundredths) / 100;
      assert.equal(result.completePortions, expectedPortions,
        `${mixtureHundredths}/100 cups at ${portionHundredths}/100 cup each`);
      assert.ok(Math.abs(result.remainderCups - expectedRemainder) < 1e-10);
    }
  }
});
