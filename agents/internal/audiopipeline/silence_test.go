package audiopipeline

import (
	"testing"

	"github.com/pion/opus"
)

// The hardcoded packets replace a runtime Opus encoder, so check that every
// frame size the padding loop can pick exists and decodes to exactly that many
// all-zero samples.
func TestOpusSilencePacketsDecodeToSilence(t *testing.T) {
	for frameTicks := int64(maxSilenceFrameRTPTicks); frameTicks >= minSilenceFrameRTPTicks; frameTicks /= 2 {
		packet, ok := opusSilence[frameTicks]
		if !ok {
			t.Fatalf("no silence packet for %d ticks", frameTicks)
		}
		decoder, err := opus.NewDecoderWithOutput(RecordOpusSampleRate, RecordOpusChannels)
		if err != nil {
			t.Fatal(err)
		}
		pcm := make([]int16, maxSamplesPerPacket*3)
		// Decode repeatedly: silence must stay silent in steady state too.
		for i := 0; i < 10; i++ {
			n, err := decoder.DecodeToInt16(packet, pcm)
			if err != nil {
				t.Fatalf("%d ticks: decode: %v", frameTicks, err)
			}
			if int64(n) != frameTicks {
				t.Fatalf("%d ticks: decoded %d samples", frameTicks, n)
			}
			for j, v := range pcm[:n] {
				if v != 0 {
					t.Fatalf("%d ticks: sample %d = %d, want 0", frameTicks, j, v)
				}
			}
		}
	}
}
