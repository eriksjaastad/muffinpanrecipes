// Behavior tests for src/assets/muffin-converter.js. Run: node --test tests/js/
// Uses Node's built-in test runner; no dependencies.
const test = require('node:test');
const assert = require('node:assert/strict');
const { convertLoafToMuffins } = require('../../src/assets/muffin-converter.js');

// 8.5 x 4.5 x 2.5 in inside loaf pan at 2/3 fill = 63.75 in^3 = 4.416 cups of batter.
const DEFAULT_PAN = { lengthIn: 8.5, widthIn: 4.5, depthIn: 2.5, ovenF: 350, loafMinutes: 60 };

test('default pan gives standard and mini (1 1/3 tbsp per well) muffin estimates', () => {
  const result = convertLoafToMuffins(DEFAULT_PAN);
  assert.equal(result.ok, true);
  assert.ok(Math.abs(result.loafBatterCups - 4.416) < 0.001);
  assert.equal(result.standard.yieldCount, 13); // 4.416 / (1/3)
  assert.equal(result.standard.batterPerCupLabel, '1/3 cup');
  assert.equal(result.standard.checkAtMinutes, 18); // 0.3 x 60
  assert.equal(result.standard.bakeMinutesHigh, 24); // 0.4 x 60
  assert.equal(result.mini.yieldCount, 52); // floor(4.416 / (1/12))
  assert.equal(result.mini.batterPerCupLabel, '1 1/3 tbsp (1/12 cup)');
  assert.equal(result.mini.checkAtMinutes, 12); // 0.2 x 60
  assert.equal(result.mini.bakeMinutesHigh, 18); // 0.3 x 60
});

test('oven guidance keeps the loaf temperature; lowest accepted oven keeps the fallback at 200F or above', () => {
  const result = convertLoafToMuffins(DEFAULT_PAN);
  assert.equal(result.ovenF, 350);
  assert.equal(result.lowerOvenF, 325);
  assert.equal(convertLoafToMuffins({ ...DEFAULT_PAN, ovenF: 250 }).lowerOvenF, 225);
});

test('shortest accepted loaf bake gives muffin times above zero', () => {
  const shortest = convertLoafToMuffins({ ...DEFAULT_PAN, loafMinutes: 30 });
  assert.equal(shortest.mini.checkAtMinutes, 6); // 0.2 x 30, not a zero-minute check
  assert.equal(shortest.mini.bakeMinutesHigh, 9); // 0.3 x 30
});

test('90 and 120 minute loaf bakes stay within muffin ceilings, with check before bake end', () => {
  for (const loafMinutes of [90, 120]) {
    const result = convertLoafToMuffins({ ...DEFAULT_PAN, loafMinutes });
    assert.equal(result.standard.checkAtMinutes, 20, `standard check at ${loafMinutes}`); // capped from 0.3 x loaf
    assert.equal(result.standard.bakeMinutesHigh, 25, `standard bake at ${loafMinutes}`); // capped from 0.4 x loaf
    assert.equal(result.mini.checkAtMinutes, 12, `mini check at ${loafMinutes}`); // capped from 0.2 x loaf
    assert.equal(result.mini.bakeMinutesHigh, 18, `mini bake at ${loafMinutes}`); // capped from 0.3 x loaf
    for (const size of [result.standard, result.mini]) {
      assert.ok(size.checkAtMinutes < size.bakeMinutesHigh, `${loafMinutes}: check before bake end`);
    }
  }
});

test('values outside the accepted ranges are rejected and name their field', () => {
  const cases = [
    [{ lengthIn: 4.9 }, 'pan-length'],
    [{ widthIn: 0 }, 'pan-width'],
    [{ depthIn: 4.5 }, 'pan-depth'],
    [{ ovenF: 249 }, 'loaf-oven'],
    [{ ovenF: 451 }, 'loaf-oven'],
    [{ ovenF: Number('') }, 'loaf-oven'],
    [{ loafMinutes: 29 }, 'loaf-minutes'],
    [{ loafMinutes: 121 }, 'loaf-minutes'],
    [{ loafMinutes: Number('abc') }, 'loaf-minutes']
  ];
  for (const [override, field] of cases) {
    const result = convertLoafToMuffins({ ...DEFAULT_PAN, ...override });
    assert.equal(result.ok, false, JSON.stringify(override));
    assert.equal(result.field, field);
    assert.equal(result.standard, undefined);
  }
  assert.match(convertLoafToMuffins({ ...DEFAULT_PAN, widthIn: 0 }).error, /Loaf pan width must be 2–6 in/);
});
