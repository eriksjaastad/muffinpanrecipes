// Behavior tests for src/assets/muffin-converter.js. Run: node --test tests/js/
// Uses Node's built-in test runner; no dependencies.
const test = require('node:test');
const assert = require('node:assert/strict');
const { convertLoafToMuffins } = require('../../src/assets/muffin-converter.js');

// 9 x 5 x 2.75 in loaf pan at 2/3 fill = 82.5 in^3 = 5.714 cups of batter.
const NINE_BY_FIVE = { lengthIn: 9, widthIn: 5, depthIn: 2.75, ovenF: 350, loafMinutes: 60 };

test('9x5 loaf at 350F for 60 min gives standard and mini muffin estimates', () => {
  const result = convertLoafToMuffins(NINE_BY_FIVE);
  assert.equal(result.ok, true);
  assert.ok(Math.abs(result.loafBatterCups - 5.714) < 0.001);
  assert.equal(result.standard.yieldCount, 17); // 5.714 / (1/3)
  assert.equal(result.standard.batterPerCupLabel, '1/3 cup');
  assert.equal(result.standard.checkAtMinutes, 18); // 0.3 x 60
  assert.equal(result.standard.bakeMinutesHigh, 24); // 0.4 x 60
  assert.equal(result.mini.yieldCount, 34); // 5.714 / (1/6)
  assert.equal(result.mini.batterPerCupLabel, '1/6 cup');
  assert.equal(result.mini.checkAtMinutes, 12); // 0.2 x 60
  assert.equal(result.mini.bakeMinutesHigh, 18); // 0.3 x 60
});

test('oven guidance keeps the loaf temperature and suggests a 25F lower fallback', () => {
  const result = convertLoafToMuffins(NINE_BY_FIVE);
  assert.equal(result.ovenF, 350);
  assert.equal(result.lowerOvenF, 325);
});

test('invalid input returns an explicit error and no numbers', () => {
  const zeroWidth = convertLoafToMuffins({ ...NINE_BY_FIVE, widthIn: 0 });
  assert.equal(zeroWidth.ok, false);
  assert.match(zeroWidth.error, /width and depth/);

  const blankOven = convertLoafToMuffins({ ...NINE_BY_FIVE, ovenF: Number('') });
  assert.equal(blankOven.ok, false);
  assert.match(blankOven.error, /°F/);

  const notANumber = convertLoafToMuffins({ ...NINE_BY_FIVE, loafMinutes: Number('abc') });
  assert.equal(notANumber.ok, false);
  assert.equal(notANumber.standard, undefined);
});
