package gateway

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
	mezon "github.com/quangledang23/mezon-sdk-go"
)

func TestRecipientIDs(t *testing.T) {
	client, err := mezon.NewMezonClient(mezon.ClientConfig{BotID: "999", Token: "token"})
	if err != nil {
		t.Fatal(err)
	}
	client.ClientID = "999"
	g := &Gateway{client: client}
	got := g.recipientIDs([]orchestratorclient.Participant{{Identity: "123"}, {Identity: "EG_guest"}, {Identity: "999"}, {Identity: " 456 "}})
	if !reflect.DeepEqual(got, []string{"123", "456"}) {
		t.Fatalf("recipients=%v", got)
	}
}

func exampleMeetingContent() *MeetingContent {
	return buildSummaryContent(MeetingMessageData{
		Summary: &orchestratorclient.RoomSummary{
			CreatedAt: "2026-11-26T10:04:00Z", FinalizedAt: "2026-11-26T10:09:24Z",
			SpeechDurations: []orchestratorclient.SpeechDuration{{ParticipantIdentity: "123", DurationSeconds: 162}},
			SummaryData: orchestratorclient.MeetingSummary{
				Summary:     `Context\nHoàng, Huy và Tâm trao đổi.\n\nKey Discussions\n- Must not appear.`,
				ActionItems: map[string][]string{"123": {"Must not appear either."}},
			},
		},
		Participants: []orchestratorclient.Participant{{Identity: "123", Name: "Tina"}, {Identity: "456", Name: "Silent attendee"}, {Identity: "999", Name: "Agent"}, {Identity: "123", Name: "Tina"}},
		BotUserID:    "999", Timezone: time.FixedZone("ICT", 7*60*60),
		DetailURL: "https://mezon.ai/developers/transcript-calls/room-1",
	})
}

func TestMeetingEmbed(t *testing.T) {
	content := exampleMeetingContent()
	card := content.Embed[0]
	if card.Title != "BẢN TÓM TẮT CUỘC HỘI THOẠI" {
		t.Fatalf("card=%+v", card)
	}
	if card.Description != "Thursday, Nov 26, 2026, 05:04 PM - 05:09 PM" {
		t.Fatal(card.Description)
	}
	want := []EmbedField{
		{Name: "Người tham gia", Value: "Cuộc họp có 2 người tham gia, diễn ra trong 5.40 phút.\n- Tina: 2.70 phút (50.00%).\n- Silent attendee: 0.00 phút (0.00%)."},
		{Name: "Nội dung cuộc hội thoại", Value: "Hoàng, Huy và Tâm trao đổi."},
	}
	if !reflect.DeepEqual(card.Fields, want) {
		t.Fatalf("fields=%+v", card.Fields)
	}
	wantComponents := []MeetingActionRow{{
		Components: []MeetingButtonComponent{{
			ID: "meeting-details", Type: 1,
			Component: MeetingLinkButton{
				Label: "Xem bản ghi chi tiết", Style: 5,
				URL: "https://mezon.ai/developers/transcript-calls/room-1",
			},
		}},
	}}
	if !reflect.DeepEqual(content.Components, wantComponents) {
		t.Fatalf("components=%+v", content.Components)
	}
	encoded, err := encodeMeetingContent(content)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(encoded), "Key Discussions") || strings.Contains(string(encoded), "Must not appear") || strings.Contains(string(encoded), "BẢN DANH SÁCH") {
		t.Fatal(string(encoded))
	}
	var payload map[string][]map[string]any
	if err := json.Unmarshal(encoded, &payload); err != nil {
		t.Fatal(err)
	}
	if _, exists := payload["embed"][0]["author"]; exists {
		t.Fatal("author heading still serialized")
	}
	var decoded MeetingContent
	if err := json.Unmarshal(encoded, &decoded); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(decoded.Components, wantComponents) {
		t.Fatalf("encoded button lost: %s", encoded)
	}
}

func TestSummaryWithoutDetailURLOmitsButton(t *testing.T) {
	content := buildSummaryContent(MeetingMessageData{
		Summary: &orchestratorclient.RoomSummary{
			SummaryData: orchestratorclient.MeetingSummary{Summary: "Meeting content"},
		},
		DetailURL: "  ",
	})
	encoded, err := encodeMeetingContent(content)
	if err != nil {
		t.Fatal(err)
	}
	var payload map[string]json.RawMessage
	if err := json.Unmarshal(encoded, &payload); err != nil {
		t.Fatal(err)
	}
	if _, exists := payload["components"]; exists {
		t.Fatalf("button without URL serialized: %s", encoded)
	}
}

func TestContextExtraction(t *testing.T) {
	for _, tc := range []struct{ input, want string }{
		{`Context\nHello\n\nKey Discussions\nHidden`, "Hello"},
		{"**Context**\r\nHello\r\n\r\n## Key Discussions\r\nHidden", "Hello"},
		{"Hello mentions Key Discussions in a sentence.", "Hello mentions Key Discussions in a sentence."},
		{"Key Discussions\nHidden", ""}, {"Context\n\nKey Discussions\nHidden", ""}, {"", ""},
	} {
		if got := summaryContext(tc.input); got != tc.want {
			t.Fatalf("input=%q got=%q want=%q", tc.input, got, tc.want)
		}
	}
	if buildSummaryContent(MeetingMessageData{}) != nil {
		t.Fatal("nil summary produced embed")
	}
}

func TestEmbedTruncation(t *testing.T) {
	content := exampleMeetingContent()
	text := "Context\n" + strings.Repeat("Hoàng 🔊 <tag> \"quoted\"\n", 1000)
	content.Embed[0].Fields[1].Value = text
	encoded, err := encodeMeetingContent(content)
	if err != nil {
		t.Fatal(err)
	}
	if mezon.UTF16Len(string(encoded)) > 4000 || !utf8.Valid(encoded) {
		t.Fatal("invalid size/Unicode")
	}
	var decoded MeetingContent
	if err := json.Unmarshal(encoded, &decoded); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(decoded.Components, content.Components) {
		t.Fatal("detail button lost")
	}
	if content.Embed[0].Fields[1].Value != text {
		t.Fatal("input was mutated")
	}
	if !strings.HasSuffix(decoded.Embed[0].Fields[1].Value, " ...") {
		t.Fatal("missing truncation marker")
	}
	content.Embed[0].Fields[0].Value = strings.Repeat("x", 5000)
	if _, err := encodeMeetingContent(content); err == nil {
		t.Fatal("oversized metadata accepted")
	}
}
