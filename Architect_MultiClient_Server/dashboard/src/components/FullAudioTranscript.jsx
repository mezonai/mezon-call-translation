import { useEffect, useMemo, useRef, useState } from 'react';
import { buildAudioUrl } from '../services/api';
import {
  buildTimeline,
  findActiveTurns,
  isFullAudioPlayable,
} from '../utils/transcriptSync';

// A seek to a turn's start can read back a hair earlier than what was set.
const SEEK_EPSILON_SEC = 0.005;
// After the user scrolls the transcript, leave it alone for this long.
const USER_SCROLL_PAUSE_MS = 5000;

// Shown instead of the player when the mixed audio cannot be played (yet).
const fullAudioUnavailableMessage = (info) => {
  if (!info) return 'Phòng này chưa có audio tổng';
  if (info.status === 'failed') return 'Không tạo được audio tổng';
  return 'Audio tổng đang xử lý';
};

/**
 * Transcript turns synced with the room's mixed audio: every turn being spoken is highlighted
 * (several, all the same way, when people talk over each other; none in a silence) and the
 * first of them is scrolled into view; clicking a turn's header (time + speaker) seeks the
 * audio there and plays. Only the header is clickable so the text stays free to select/copy.
 */
const FullAudioTranscript = ({ messages, fullAudioInfo, participantLabel }) => {
  const audioRef = useRef(null);
  const listRef = useRef(null);
  const itemRefs = useRef([]);
  const userScrollUntil = useRef(0);
  const [activeTurns, setActiveTurns] = useState(() => new Set());

  const playable = isFullAudioPlayable(fullAudioInfo);
  const { items, order } = useMemo(
    () => buildTimeline(messages, playable ? fullAudioInfo.start_ns : null),
    [messages, playable, fullAudioInfo?.start_ns]
  );
  const anySeekable = order.length > 0;

  const syncToTime = (t) => {
    const next = findActiveTurns(order, t + SEEK_EPSILON_SEC);
    // Keep the same Set object while nothing changes, so React doesn't re-render ~4 times a second.
    setActiveTurns((prev) => (
      prev.size === next.size && [...next].every((i) => prev.has(i)) ? prev : next
    ));
  };
  // The turn to keep in view: the first highlighted one in the list (null in a silence).
  const scrollTarget = activeTurns.size > 0 ? Math.min(...activeTurns) : null;

  const handleTimeUpdate = () => {
    if (audioRef.current) syncToTime(audioRef.current.currentTime);
  };

  const pauseAutoScroll = () => {
    userScrollUntil.current = Date.now() + USER_SCROLL_PAUSE_MS;
  };

  // Keep the highlighted turn(s) in view (inside the transcript box only, never the whole page).
  useEffect(() => {
    const list = listRef.current;
    const item = scrollTarget === null ? null : itemRefs.current[scrollTarget];
    if (!list || !item || Date.now() < userScrollUntil.current) return;
    const top = item.getBoundingClientRect().top - list.getBoundingClientRect().top + list.scrollTop;
    const relative = top - list.scrollTop;
    if (relative < list.clientHeight * 0.1 || relative > list.clientHeight * 0.6) {
      list.scrollTo({ top: Math.max(0, top - list.clientHeight / 3), behavior: 'smooth' });
    }
  }, [scrollTarget]);

  const seekTo = (index) => {
    const start = items[index]?.start;
    const audio = audioRef.current;
    if (start === null || start === undefined || !audio) return;
    audio.currentTime = start;
    syncToTime(start);
    audio.play().catch(() => {});
  };

  return (
    <div className="border border-gray-200 rounded-lg p-6 space-y-4">
      {playable ? (
        <div>
          <audio
            ref={audioRef}
            controls
            preload="metadata"
            className="w-full"
            src={buildAudioUrl(fullAudioInfo.filename)}
            onTimeUpdate={handleTimeUpdate}
            onSeeked={handleTimeUpdate}
          >
            Your browser does not support the audio element.
          </audio>
          {!anySeekable && (
            <p className="mt-2 text-sm text-gray-500">
              Transcript này chưa có mốc thời gian nên không đồng bộ được với audio tổng.
            </p>
          )}
        </div>
      ) : (
        <div className="text-center py-3 bg-gray-50 rounded border border-gray-200 text-gray-500 text-sm">
          {fullAudioUnavailableMessage(fullAudioInfo)}
        </div>
      )}

      <div
        ref={listRef}
        className="bg-gray-50 rounded p-4 max-h-[600px] overflow-y-auto"
        onWheel={pauseAutoScroll}
        onTouchMove={pauseAutoScroll}
        onKeyDown={pauseAutoScroll}
        onPointerDown={(e) => {
          // A press on the box itself (its scrollbar), not on a turn.
          if (e.target === e.currentTarget) pauseAutoScroll();
        }}
      >
        <div className="space-y-1">
          {messages.map((item, idx) => {
            const seekable = playable && items[idx]?.start !== null;
            const isActive = playable && activeTurns.has(idx);
            const headerTone = isActive ? 'bg-amber-100 border-amber-500' : 'bg-blue-50 border-blue-500';
            return (
              <div
                key={idx}
                ref={(el) => { itemRefs.current[idx] = el; }}
                aria-current={isActive ? 'true' : undefined}
                className={`rounded transition-colors ${isActive ? 'bg-amber-50' : ''}`}
              >
                {/* Header with timestamp and participant_id -- the only clickable part */}
                <div
                  onClick={seekable ? () => seekTo(idx) : undefined}
                  onKeyDown={seekable ? (e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      // Handled here: don't let the transcript box take it as the user scrolling.
                      e.stopPropagation();
                      seekTo(idx);
                    }
                  } : undefined}
                  role={seekable ? 'button' : undefined}
                  tabIndex={seekable ? 0 : undefined}
                  title={seekable ? 'Phát audio tổng từ đây' : undefined}
                  className={`flex items-center gap-3 px-3 py-2 border-l-4 mt-3 ${headerTone} ${seekable ? 'cursor-pointer hover:brightness-95' : ''}`}
                >
                  <span className="px-2 py-0.5 bg-blue-600 text-white rounded text-xs font-semibold font-mono">
                    {item.timestamp}
                  </span>
                  <span className="font-bold text-gray-900 text-sm">
                    {participantLabel(item.participant_id)}
                  </span>
                </div>

                {/* Content - simple style */}
                <div className="px-3 py-1 text-gray-700 leading-relaxed whitespace-pre-wrap">
                  {item.content}
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
};

export default FullAudioTranscript;
