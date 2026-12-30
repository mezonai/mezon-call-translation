// Sync between the room's mixed audio (full-audio.ogg) and the transcript turns
// (rooms_summary.messages).
//
// turn.start_ns / turn.end_ns / full_audio_info.start_ns are epoch nanoseconds sent as
// strings: they exceed 2^53, so they are subtracted as BigInt. Only the (small) difference
// is converted to a Number, then divided as a float so the fractional seconds are kept
// (BigInt division would truncate them).

export const PLAYABLE_FULL_AUDIO_STATUSES = ['completed', 'partial'];

const toBigInt = (value) => (typeof value === 'string' && /^\d+$/.test(value) ? BigInt(value) : null);

/** Seconds from originNs to ns (may be negative), or null if either is missing/invalid. */
export const nsOffsetSec = (ns, originNs) => {
  const a = toBigInt(ns);
  const b = toBigInt(originNs);
  if (a === null || b === null) return null;
  return Number(a - b) / 1e9;
};

export const isFullAudioPlayable = (info) =>
  Boolean(info)
  && PLAYABLE_FULL_AUDIO_STATUSES.includes(info.status)
  && Boolean(info.filename)
  && toBigInt(info.start_ns) !== null;

/**
 * Position of every turn in the mixed file.
 * items[i] = { index: i, start, end } in seconds; start is null when the turn cannot be
 *   seeked to (no start_ns, e.g. a summary made before this feature, or a negative offset).
 * order = the seekable items sorted by start, for findActiveTurns.
 */
export const buildTimeline = (messages, originNs) => {
  const items = (messages || []).map((message, index) => {
    const start = nsOffsetSec(message?.start_ns, originNs);
    if (start === null || start < 0) return { index, start: null, end: null };
    const end = nsOffsetSec(message?.end_ns, originNs);
    return { index, start, end: end !== null && end >= start ? end : start };
  });
  const order = items
    .filter((item) => item.start !== null)
    .sort((a, b) => a.start - b.start || a.index - b.index);
  return { items, order };
};

/** Position in `order` of the last turn starting at or before t (binary search), or -1. */
const lastStartedAt = (order, t) => {
  let lo = 0;
  let hi = order.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (order[mid].start <= t) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
};

/**
 * The turns being spoken at t seconds (start <= t < end), as a Set of message indexes.
 * Several when people talk over each other -- they are all highlighted the same way, none is
 * "the main one". Empty before the first turn and in the silences between turns.
 */
export const findActiveTurns = (order, t) => {
  const result = new Set();
  for (let pos = lastStartedAt(order, t); pos >= 0; pos -= 1) {
    if (order[pos].end > t) result.add(order[pos].index);
  }
  return result;
};
