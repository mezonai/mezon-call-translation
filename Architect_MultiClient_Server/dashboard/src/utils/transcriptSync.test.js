// Run: npm test  (node's built-in test runner, no extra dependency)
import assert from 'node:assert/strict';
import test from 'node:test';

import { buildTimeline, findActiveTurns, isFullAudioPlayable, nsOffsetSec } from './transcriptSync.js';

const ORIGIN = 1797931005147207936n; // epoch ns, above 2^53 like real data
const ns = (sec) => String(ORIGIN + BigInt(Math.round(sec * 1e9)));
const at = (order, t) => [...findActiveTurns(order, t)].sort((a, b) => a - b);

test('nsOffsetSec keeps nanosecond precision above 2^53 and the fractional seconds', () => {
  assert.equal(nsOffsetSec(String(ORIGIN + 1n), String(ORIGIN)), 1e-9);
  assert.equal(nsOffsetSec(ns(6.18), String(ORIGIN)), 6.18);
  assert.equal(nsOffsetSec(ns(-2), String(ORIGIN)), -2);
});

test('nsOffsetSec returns null for missing or malformed values', () => {
  for (const bad of [undefined, null, '', '12a', 123, '-5']) {
    assert.equal(nsOffsetSec(bad, String(ORIGIN)), null);
    assert.equal(nsOffsetSec(String(ORIGIN), bad), null);
  }
});

test('isFullAudioPlayable needs a final playable status, a filename and a start_ns', () => {
  const ok = { status: 'completed', filename: 'r/full-audio.ogg', start_ns: String(ORIGIN) };
  assert.equal(isFullAudioPlayable(ok), true);
  assert.equal(isFullAudioPlayable({ ...ok, status: 'partial' }), true);
  for (const status of ['pending', 'processing', 'failed']) {
    assert.equal(isFullAudioPlayable({ ...ok, status }), false);
  }
  assert.equal(isFullAudioPlayable({ ...ok, filename: '' }), false);
  assert.equal(isFullAudioPlayable({ ...ok, start_ns: undefined }), false);
  assert.equal(isFullAudioPlayable(null), false);
});

test('buildTimeline marks old turns (no start_ns) and turns before the mix start as not seekable', () => {
  const messages = [
    { start_ns: ns(1), end_ns: ns(2) },
    { timestamp: '10:00:00' }, // summary made before this feature
    { start_ns: ns(-3), end_ns: ns(-1) },
  ];
  const { items, order } = buildTimeline(messages, String(ORIGIN));
  assert.deepEqual(items.map((i) => i.start), [1, null, null]);
  assert.deepEqual(order.map((i) => i.index), [0]);
});

test('findActiveTurns highlights every turn being spoken, and none in a silence', () => {
  const messages = [[6.18, 9.72], [6.2, 10.44], [10.22, 12.8], [20, 34], [24, 26]]
    .map(([s, e]) => ({ start_ns: ns(s), end_ns: ns(e) }));
  const { order } = buildTimeline(messages, String(ORIGIN));

  assert.deepEqual(at(order, 0), []); // before the first turn
  assert.deepEqual(at(order, 7), [0, 1]); // talking over each other: both
  assert.deepEqual(at(order, 10), [1]);
  assert.deepEqual(at(order, 15), []); // silence
  assert.deepEqual(at(order, 25), [3, 4]);
  assert.deepEqual(at(order, 27), [3]); // the short one ended inside the long one
  assert.deepEqual(at(order, 34), []); // end is exclusive
});

test('findActiveTurns matches a brute-force scan', () => {
  let seed = 42;
  const rand = () => ((seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648);
  for (let round = 0; round < 50; round += 1) {
    const messages = Array.from({ length: 60 }, () => {
      const s = rand() * 100;
      return { start_ns: ns(s), end_ns: ns(s + rand() * 8) };
    });
    const { items, order } = buildTimeline(messages, String(ORIGIN));
    for (let k = 0; k < 20; k += 1) {
      const t = rand() * 110;
      const expected = items.filter((i) => i.start !== null && i.start <= t && i.end > t).map((i) => i.index);
      assert.deepEqual(at(order, t), expected.sort((a, b) => a - b));
    }
  }
});
