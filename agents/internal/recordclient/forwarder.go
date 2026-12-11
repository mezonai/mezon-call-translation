package recordclient

import (
	"context"
	"errors"
	"fmt"
	"io"
	"sync/atomic"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/mezonai/mezon-call-translation/agents/internal/logging"
	"github.com/mezonai/mezon-call-translation/agents/internal/recordpb"
)

// SessionMeta is the SessionStart handshake for one forwarding session.
type SessionMeta struct {
	RoomID              string
	TrackID             string
	ParticipantIdentity string
	Source              string // "mic" | "screen"
	SampleRate          int32
	Channels            int32
	Format              string
}

// Forwarder is one forwarding session for one track. Not reused across
// tracks.
//
// SendOgg and Close must only ever be called from a single goroutine (never
// concurrently with each other) -- droppedSinceFlush/closed are plain
// fields, not synchronized, by design: the intended caller
// (internal/recording.Bridge) already guarantees this per track, see
// rtcagent.PeerAgent's OnAudioPacket/OnTrackEnded doc. rejected is the one
// exception -- it's written by the reader goroutine below and read from
// SendOgg's goroutine, so it's an atomic.
type Forwarder struct {
	stream  recordpb.RecordingIngest_StreamAudioClient
	trackID string

	queue             chan *recordpb.AudioChunk
	droppedSinceFlush int
	closed            bool
	rejected          atomic.Bool

	writerDone chan struct{}
	readerDone chan struct{}
}

// NewForwarder opens the bidi stream and starts a session for one track.
// Callers must treat a non-nil error as "no recording for this session",
// never as fatal to whatever produced the audio.
func NewForwarder(client *Client, meta SessionMeta, maxQueueSize int) (*Forwarder, error) {
	stream, err := client.stub.StreamAudio(context.Background())
	if err != nil {
		return nil, fmt.Errorf("recordclient: open stream for track=%s: %w", meta.TrackID, err)
	}

	f := &Forwarder{
		stream:     stream,
		trackID:    meta.TrackID,
		queue:      make(chan *recordpb.AudioChunk, maxQueueSize),
		writerDone: make(chan struct{}),
		readerDone: make(chan struct{}),
	}

	// Enqueued before the writer goroutine starts, so it's always the first
	// item on the wire regardless of how fast the caller starts sending audio.
	f.queue <- &recordpb.AudioChunk{Payload: &recordpb.AudioChunk_Start{Start: &recordpb.SessionStart{
		RoomId:              meta.RoomID,
		TrackId:             meta.TrackID,
		ParticipantIdentity: meta.ParticipantIdentity,
		Source:              meta.Source,
		SampleRate:          meta.SampleRate,
		Channels:            meta.Channels,
		Format:              meta.Format,
	}}}

	go f.writeLoop()
	go f.readLoop()

	return f, nil
}

// SendOgg enqueues the next consecutive Ogg fragment. Non-blocking: if the internal queue is
// full (record-service, or the network to it, can't keep up), the frame is
// dropped and counted rather than ever blocking the caller. The count is
// reported to record-service on the next successful send, or folded into
// the final Close() if it never recovers.
func (f *Forwarder) SendOgg(ogg []byte) {
	if f.closed || f.rejected.Load() {
		return
	}
	if f.droppedSinceFlush > 0 {
		select {
		case f.queue <- &recordpb.AudioChunk{Payload: &recordpb.AudioChunk_Dropped{Dropped: &recordpb.DroppedFrames{Count: int32(f.droppedSinceFlush)}}}:
			f.droppedSinceFlush = 0
		default:
			f.droppedSinceFlush++
			return
		}
	}
	select {
	case f.queue <- &recordpb.AudioChunk{Payload: &recordpb.AudioChunk_Ogg{Ogg: ogg}}:
	default:
		f.droppedSinceFlush++
	}
}

func (f *Forwarder) writeLoop() {
	defer close(f.writerDone)
	for item := range f.queue {
		if err := f.stream.Send(item); err != nil {
			log := logging.L.Error
			// After a rejection the server closes the stream; readLoop has already reported why.
			if cancelled(err) || f.rejected.Load() {
				log = logging.L.Warn
			}
			log("recordclient: write loop stopped", append(logging.ErrAttrs(err), "track_id", f.trackID)...)
			return
		}
	}
	_ = f.stream.CloseSend()
}

// cancelled reports a stream that ended because this side shut it down, which
// is not a recording failure.
func cancelled(err error) bool {
	return errors.Is(err, context.Canceled) || status.Code(err) == codes.Canceled
}

func (f *Forwarder) readLoop() {
	defer close(f.readerDone)
	for {
		ack, err := f.stream.Recv()
		if err != nil {
			if !errors.Is(err, io.EOF) {
				log := logging.L.Error
				if cancelled(err) {
					log = logging.L.Warn
				}
				log("recordclient: read loop stopped", append(logging.ErrAttrs(err), "track_id", f.trackID)...)
			}
			return
		}
		switch ack.GetStatus() {
		case "accepted":
			logging.L.Info("recordclient: session accepted", "track_id", f.trackID, "object_key", ack.GetObjectKey())
		case "rejected":
			f.rejected.Store(true)
			logging.L.Error("recordclient: session rejected", "track_id", f.trackID, "error", ack.GetError())
		case "completed":
			logging.L.Info("recordclient: session completed", "track_id", f.trackID)
		}
	}
}

// closeGrace bounds how long Close waits for the write/read loops to finish
// flushing to record-service. Deliberately small and shared across both
// loops (one deadline, not two sequential ones): this guards against
// record-service/network being slow or down, not against genuinely
// necessary work -- if it's actually down, waiting longer doesn't help, and
// whatever's still buffered locally is already best-effort (SendOgg already
// drops under backpressure, see its doc).
const closeGrace = 2 * time.Second

// Close flushes any pending drop count, signals the write loop to stop, and
// waits (briefly, see closeGrace) for both loops to finish. Must be called
// from the same goroutine as SendOgg -- see the Forwarder doc.
func (f *Forwarder) Close() {
	if f.closed {
		return
	}
	f.closed = true

	if f.droppedSinceFlush > 0 {
		select {
		case f.queue <- &recordpb.AudioChunk{Payload: &recordpb.AudioChunk_Dropped{Dropped: &recordpb.DroppedFrames{Count: int32(f.droppedSinceFlush)}}}:
		default:
		}
		f.droppedSinceFlush = 0
	}
	close(f.queue)

	deadline := time.After(closeGrace)
	select {
	case <-f.writerDone:
	case <-deadline:
		return
	}
	select {
	case <-f.readerDone:
	case <-deadline:
	}
}
