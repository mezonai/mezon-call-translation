package audiopipeline

import (
	"encoding/binary"
	"sync"
	"testing"
	"time"

	"github.com/pion/rtp"

	"github.com/mezonai/mezon-call-translation/agents/internal/opusenc"
	"github.com/mezonai/mezon-call-translation/agents/internal/rtcagent"
)

const testSSRC = 42

type fakeSink struct {
	mu         sync.Mutex
	data       []byte
	closed     bool
	closeCount int
}

func (f *fakeSink) SendOgg(ogg []byte) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.data = append(f.data, ogg...)
}

func (f *fakeSink) Close() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.closed = true
	f.closeCount++
}

func (f *fakeSink) snapshot() (int, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.data), f.closed
}

func (f *fakeSink) oggData() []byte {
	f.mu.Lock()
	defer f.mu.Unlock()
	return append([]byte(nil), f.data...)
}

type oggPageInfo struct {
	headerType byte
	serial     uint32
	granule    uint64
	body       []byte
}

func parseOggPages(t *testing.T, data []byte) []oggPageInfo {
	t.Helper()
	var pages []oggPageInfo
	for offset := 0; offset < len(data); {
		if offset+27 > len(data) || string(data[offset:offset+4]) != "OggS" {
			t.Fatalf("invalid Ogg page at byte %d", offset)
		}
		segmentCount := int(data[offset+26])
		segmentEnd := offset + 27 + segmentCount
		if segmentEnd > len(data) {
			t.Fatalf("truncated segment table at byte %d", offset)
		}
		payloadLen := 0
		for _, size := range data[offset+27 : segmentEnd] {
			payloadLen += int(size)
		}
		pageEnd := segmentEnd + payloadLen
		if pageEnd > len(data) {
			t.Fatalf("truncated Ogg page at byte %d", offset)
		}
		pages = append(pages, oggPageInfo{
			headerType: data[offset+5],
			granule:    binary.LittleEndian.Uint64(data[offset+6:]),
			serial:     binary.LittleEndian.Uint32(data[offset+14:]),
			body:       data[segmentEnd:pageEnd],
		})
		offset = pageEnd
	}
	return pages
}

// oggDuration returns the playable duration a decoder produces: the final
// granule position minus the OpusHead pre-skip.
func oggDuration(t *testing.T, data []byte) time.Duration {
	t.Helper()
	pages := parseOggPages(t, data)
	var largest uint64
	for _, page := range pages {
		if page.granule != ^uint64(0) && page.granule > largest {
			largest = page.granule
		}
	}
	preSkip := uint64(oggPreSkip(t, pages))
	if largest < preSkip {
		t.Fatalf("final granule %d is below pre-skip %d", largest, preSkip)
	}
	return time.Duration(largest-preSkip) * time.Second / RecordOpusSampleRate
}

// oggPreSkip reads the pre-skip field (RFC 7845 section 5.1) from the OpusHead
// packet on the first page.
func oggPreSkip(t *testing.T, pages []oggPageInfo) uint16 {
	t.Helper()
	if len(pages) == 0 || len(pages[0].body) < 19 || string(pages[0].body[:8]) != "OpusHead" {
		t.Fatal("first Ogg page is not an OpusHead")
	}
	return binary.LittleEndian.Uint16(pages[0].body[10:12])
}

func newTimelineTest(t *testing.T) (*recordTimeline, *fakeSink, opusenc.Encoder) {
	t.Helper()
	sink := &fakeSink{}
	timeline, err := newRecordTimeline(sink, testSSRC)
	if err != nil {
		t.Fatalf("newRecordTimeline: %v", err)
	}
	encoder, err := opusenc.New(RecordOpusSampleRate, RecordOpusChannels)
	if err != nil {
		t.Fatalf("opusenc.New: %v", err)
	}
	return timeline, sink, encoder
}

func sendOggTestPacket(
	t *testing.T,
	timeline *recordTimeline,
	encoder opusenc.Encoder,
	ssrc, timestamp uint32,
	ticks int,
	now time.Time,
	newBinding bool,
) *oggStreamTransition {
	t.Helper()
	payload, err := encoder.Encode(make([]int16, ticks*RecordOpusChannels))
	if err != nil {
		t.Fatalf("encode packet: %v", err)
	}
	transition, err := timeline.sendAllOgg(
		&rtp.Packet{Header: rtp.Header{SSRC: ssrc, Timestamp: timestamp}, Payload: payload},
		uint32(ticks), now, newBinding,
	)
	if err != nil {
		t.Fatalf("sendAllOgg: %v", err)
	}
	return transition
}

func TestRecordTimeline_PadsOggSilenceUsingRTPTime(t *testing.T) {
	r, sink, encoder := newTimelineTest(t)
	t0 := time.Now()
	const firstTimestamp = 100000
	sendOggTestPacket(t, r, encoder, testSSRC, firstTimestamp, 480, t0, false)
	if err := r.onTick(t0.Add(2 * time.Second)); err != nil {
		t.Fatal(err)
	}
	sendOggTestPacket(t, r, encoder, testSSRC, firstTimestamp+100800, 480, t0.Add(2100*time.Millisecond), false)

	if got, want := oggDuration(t, sink.oggData()), 2110*time.Millisecond; got != want {
		t.Fatalf("Ogg duration = %s, want %s", got, want)
	}
	r.close(t0.Add(2100 * time.Millisecond))
}

func TestRecordTimeline_LatePacketDoesNotRewindOgg(t *testing.T) {
	r, sink, encoder := newTimelineTest(t)
	t0 := time.Now()
	const ts = 700000
	sendOggTestPacket(t, r, encoder, testSSRC, ts, 960, t0, false)
	sendOggTestPacket(t, r, encoder, testSSRC, ts+960, 960, t0.Add(20*time.Millisecond), false)
	sendOggTestPacket(t, r, encoder, testSSRC, ts, 960, t0.Add(21*time.Millisecond), false)
	sendOggTestPacket(t, r, encoder, testSSRC, ts+1920, 960, t0.Add(40*time.Millisecond), false)
	if got := oggDuration(t, sink.oggData()); got != 60*time.Millisecond {
		t.Fatalf("Ogg duration = %s, want 60ms", got)
	}
	r.close(t0.Add(40 * time.Millisecond))
}

func TestRecordTimeline_SSRCChangeKeepsSingleOggStream(t *testing.T) {
	r, sink, encoder := newTimelineTest(t)
	t0 := time.Now()
	sendOggTestPacket(t, r, encoder, testSSRC, 900000, 960, t0, false)
	const rotatedSSRC = 99
	transition := sendOggTestPacket(t, r, encoder, rotatedSSRC, 12345, 960, t0.Add(20*time.Millisecond), false)
	if transition == nil || transition.reason != "ssrc_rotation" || transition.oldSSRC != testSSRC || transition.newSSRC != rotatedSSRC {
		t.Fatalf("transition = %+v", transition)
	}
	// Back-to-back packets: no silence across the SSRC change.
	if got := oggDuration(t, sink.oggData()); got != 40*time.Millisecond {
		t.Fatalf("Ogg duration = %s, want 40ms", got)
	}
	r.close(t0.Add(40 * time.Millisecond))
	assertSingleLogicalStream(t, sink.oggData())
	if sink.closeCount != 1 {
		t.Fatalf("sink close count = %d, want 1", sink.closeCount)
	}
}

func TestRecordTimeline_BindingChangeWithReusedSSRCPadsByArrivalTime(t *testing.T) {
	r, sink, encoder := newTimelineTest(t)
	t0 := time.Now()
	sendOggTestPacket(t, r, encoder, testSSRC, 900000, 960, t0, false)
	// New binding: unrelated RTP clock (timestamp 5), so the 480ms gap comes
	// from arrival time (500ms minus the first packet's 20ms).
	transition := sendOggTestPacket(t, r, encoder, testSSRC, 5, 960, t0.Add(500*time.Millisecond), true)
	if transition == nil || transition.reason != "binding_change" {
		t.Fatalf("transition = %+v, want binding_change", transition)
	}
	// RTP timing resumes within the new binding.
	sendOggTestPacket(t, r, encoder, testSSRC, 5+960, 960, t0.Add(520*time.Millisecond), false)
	if got := oggDuration(t, sink.oggData()); got != 540*time.Millisecond {
		t.Fatalf("Ogg duration = %s, want 540ms", got)
	}
	r.close(t0.Add(520 * time.Millisecond))
	assertSingleLogicalStream(t, sink.oggData())
}

func TestRecordTimeline_ManyBindingChangesDoNotDriftOrChain(t *testing.T) {
	r, sink, encoder := newTimelineTest(t)
	now := time.Now()
	const bindings, packetsPerBinding = 100, 25
	for b := 0; b < bindings; b++ {
		ts := uint32(b * 7777) // unrelated RTP clock per binding
		for i := 0; i < packetsPerBinding; i++ {
			sendOggTestPacket(t, r, encoder, uint32(testSSRC+b%2), ts, 960, now, i == 0)
			ts += 960
			now = now.Add(20 * time.Millisecond)
		}
		now = now.Add(500 * time.Millisecond)
	}
	// 100 x 500ms audio + 99 x 500ms gaps between bindings.
	if got, want := oggDuration(t, sink.oggData()), 99500*time.Millisecond; got != want {
		t.Fatalf("Ogg duration = %s, want %s", got, want)
	}
	r.close(now)
	assertSingleLogicalStream(t, sink.oggData())
}

// After an SSRC change, later packets of the new SSRC must use normal RTP
// timing again: network jitter must not insert silence and duplicates must be
// dropped. Comparing against the fixed Ogg SSRC instead of the last input SSRC
// would treat every packet as a new binding.
func TestRecordTimeline_JitterAfterSSRCChangeUsesRTPTiming(t *testing.T) {
	r, sink, encoder := newTimelineTest(t)
	t0 := time.Now()
	sendOggTestPacket(t, r, encoder, testSSRC, 1000, 960, t0, false)

	const newSSRC = 99
	transitions := 0
	now := t0.Add(20 * time.Millisecond)
	ts := uint32(50000)
	for i := 0; i < 50; i++ {
		arrival := now
		if i >= 10 && i <= 13 {
			arrival = now.Add(60 * time.Millisecond) // delayed, then delivered in a burst
		}
		if sendOggTestPacket(t, r, encoder, newSSRC, ts, 960, arrival, false) != nil {
			transitions++
		}
		if i == 20 {
			sendOggTestPacket(t, r, encoder, newSSRC, ts, 960, arrival, false) // duplicate
		}
		ts += 960
		now = now.Add(20 * time.Millisecond)
	}

	if transitions != 1 {
		t.Fatalf("transitions = %d, want 1 (only the first packet of the new SSRC)", transitions)
	}
	// 1 packet before the change + 50 packets after it, no extra silence.
	if got := oggDuration(t, sink.oggData()); got != 1020*time.Millisecond {
		t.Fatalf("Ogg duration = %s, want 1.02s", got)
	}
	r.close(now)
	assertSingleLogicalStream(t, sink.oggData())
}

// Decoders drop the OpusHead pre-skip from the start of the stream. The
// recording therefore starts with exactly that much silence, so 3s of RTP
// audio plays back as the full 3.00s and starts at started_at_ns, not 80ms
// early with its first 80ms cut.
func TestRecordTimeline_PreSkipKeepsFullAudio(t *testing.T) {
	r, sink, encoder := newTimelineTest(t)
	now := time.Now()
	ts := uint32(1000)
	for i := 0; i < 150; i++ { // 150 x 20ms = 3s
		sendOggTestPacket(t, r, encoder, testSSRC, ts, 960, now, false)
		ts += 960
		now = now.Add(20 * time.Millisecond)
	}
	r.close(now) // track ends right as the last packet finishes

	data := sink.oggData()
	pages := parseOggPages(t, data)
	if got := oggPreSkip(t, pages); got != oggOpusPreSkipTicks {
		t.Fatalf("OpusHead pre-skip = %d, want %d (oggwriter default changed?)", got, oggOpusPreSkipTicks)
	}
	if got := oggDuration(t, data); got != 3*time.Second {
		t.Fatalf("playable duration = %s, want 3s", got)
	}
}

// assertSingleLogicalStream checks the recording is one Ogg logical stream:
// chained streams make decoders drop each link's pre-skip (80ms of real
// audio) and make duration probes read only the last link.
func assertSingleLogicalStream(t *testing.T, data []byte) {
	t.Helper()
	pages := parseOggPages(t, data)
	var bos, eos int
	for _, page := range pages {
		if page.serial != pages[0].serial {
			t.Fatalf("found serial %d, want only %d", page.serial, pages[0].serial)
		}
		if page.headerType&0x02 != 0 {
			bos++
		}
		if page.headerType&0x04 != 0 {
			eos++
		}
	}
	if bos != 1 || eos != 1 {
		t.Fatalf("BOS=%d EOS=%d, want one logical stream", bos, eos)
	}
}

func TestBridge_HandleTrackEndedClosesRecordSink(t *testing.T) {
	sink := &fakeSink{}
	info := rtcagent.TrackInfo{Mid: "0", UserID: 1, PeerID: 42, Kind: rtcagent.KindAudio}
	b := NewBridge(func(rtcagent.TrackInfo) Sink { return sink })
	b.sessionFor(info, testSSRC)
	b.HandleTrackEnded(info)
	if _, closed := sink.snapshot(); !closed {
		t.Error("sink should be closed after HandleTrackEnded")
	}
}

func TestBridge_StaleTrackEndedDoesNotCloseNewBindingRevision(t *testing.T) {
	b := NewBridge(nil)
	oldInfo := rtcagent.TrackInfo{Mid: "3", UserID: 111, PeerID: 10, Kind: rtcagent.KindAudio, BindingRevision: 1}
	newInfo := rtcagent.TrackInfo{Mid: "3", UserID: 111, PeerID: 10, Kind: rtcagent.KindAudio, BindingRevision: 2}
	oldSession := b.sessionFor(oldInfo, testSSRC)
	newSession := b.sessionFor(newInfo, testSSRC)
	if oldSession == newSession {
		t.Fatal("new binding revision reused old session")
	}
	b.HandleTrackEnded(oldInfo)
	b.mu.Lock()
	got := b.sessions["3"]
	b.mu.Unlock()
	if got != newSession {
		t.Fatal("stale end notification removed new binding")
	}
}
