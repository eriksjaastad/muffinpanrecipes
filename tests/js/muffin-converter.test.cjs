// Behavior tests for src/assets/muffin-converter.js. Run: node --test tests/js/
// Uses Node's built-in test runner; no dependencies.
const test = require('node:test');
const assert = require('node:assert/strict');
const {
  convertQuickBreadToMuffins,
  LIMITS,
  OVEN_OPTIONS,
} = require('../../src/assets/muffin-converter.js');

const DEFAULT_INPUT = { batterCups: 4, ovenF: 350 };

test('four cups of quick-bread batter gives an approximate standard-muffin plan', () => {
  const result = convertQuickBreadToMuffins(DEFAULT_INPUT);
  assert.equal(result.ok, true);
  assert.equal(result.batterCups, 4);
  assert.equal(result.yieldCount, 12);
  assert.equal(result.portionLabel, 'about 1/3 cup per well');
  assert.equal(result.bakeTimeLabel, 'about 30 minutes');
  assert.equal(result.bakeMinutesLow, 30);
  assert.equal(result.bakeMinutesHigh, 30);
});

test('supported quick-bread schedules use the stated temperature windows', () => {
  const expected = {
    350: ['about 30 minutes', 30, 30],
    375: ['23–28 minutes', 23, 28],
    400: ['20–25 minutes', 20, 25],
  };
  assert.deepEqual(OVEN_OPTIONS, [350, 375, 400]);
  for (const ovenF of OVEN_OPTIONS) {
    const result = convertQuickBreadToMuffins({ batterCups: 4, ovenF });
    assert.equal(result.ok, true);
    assert.equal(result.bakeTimeLabel, expected[ovenF][0]);
    assert.equal(result.bakeMinutesLow, expected[ovenF][1]);
    assert.equal(result.bakeMinutesHigh, expected[ovenF][2]);
  }
});

test('yield scales approximately with prepared batter volume', () => {
  assert.equal(convertQuickBreadToMuffins({ batterCups: 2, ovenF: 375 }).yieldCount, 6);
  assert.equal(convertQuickBreadToMuffins({ batterCups: 4.5, ovenF: 375 }).yieldCount, 13);
});

test('every accepted yield fits within the supplied batter', () => {
  for (let hundredths = 34; hundredths <= 2000; hundredths += 1) {
    const batterCups = hundredths / 100;
    const result = convertQuickBreadToMuffins({ batterCups, ovenF: 350 });
    assert.equal(result.ok, true, String(batterCups));
    assert.ok(
      result.yieldCount * result.portionCups <= batterCups + Number.EPSILON * 8,
      `planned ${result.yieldCount} portions from ${batterCups} cups`,
    );
  }
});

test('prepared batter volume must be a positive number', () => {
  assert.equal(LIMITS.batterCups.unit, 'cups');
  for (const batterCups of [0, -1, Number(''), Number('abc')]) {
    const result = convertQuickBreadToMuffins({ batterCups, ovenF: 350 });
    assert.equal(result.ok, false, String(batterCups));
    assert.equal(result.field, 'batter-cups');
  }
});

test('less than one standard-muffin portion is rejected', () => {
  const result = convertQuickBreadToMuffins({ batterCups: 0.25, ovenF: 350 });
  assert.equal(result.ok, false);
  assert.equal(result.field, 'batter-cups');
  assert.match(result.error, /at least 1\/3 cup/);
});

test('a volume that would overflow the yield fails closed', () => {
  const result = convertQuickBreadToMuffins({
    batterCups: Number.MAX_VALUE,
    ovenF: 350,
  });
  assert.equal(result.ok, false);
  assert.equal(result.field, 'batter-cups');
  assert.match(result.error, /too large to calculate safely/);
});

test('only supported oven schedules are accepted', () => {
  for (const ovenF of [349, 351, 425, Number(''), Number('abc')]) {
    const result = convertQuickBreadToMuffins({ batterCups: 4, ovenF });
    assert.equal(result.ok, false, String(ovenF));
    assert.equal(result.field, 'oven-temperature');
    assert.match(result.error, /350, 375, or 400/);
  }
});
