package gateway

import (
	"reflect"
	"strings"
	"testing"
	"time"

	mezon "github.com/quangledang23/mezon-sdk-go"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

func TestRecipientIDs(t *testing.T) {
	client, err := mezon.NewMezonClient(mezon.ClientConfig{BotID: "999", Token: "token"})
	if err != nil {
		t.Fatal(err)
	}
	client.ClientID = "999"
	g := &Gateway{client: client}

	got := g.recipientIDs([]orchestratorclient.Participant{
		{Identity: "123"},
		{Identity: "EG_guest"},
		{Identity: "999"},
		{Identity: " 456 "},
	})
	want := []string{"123", "456"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("recipientIDs() = %v, want %v", got, want)
	}
}

func TestFormatSummaryText(t *testing.T) {
	summary := &orchestratorclient.RoomSummary{
		RoomName:    "Daily",
		CreatedAt:   "2026-11-26T10:04:00Z",
		FinalizedAt: "2026-11-26T10:09:24Z",
		SpeechDurations: []orchestratorclient.SpeechDuration{
			{ParticipantIdentity: "123", DurationSeconds: 162},
		},
		SummaryData: orchestratorclient.MeetingSummary{
			Summary: `Context\nDeployment approved.\n\nKey Discussions\n- Deployment.`,
			ActionItems: map[string][]string{
				"123": {" ", "Deploy Friday (17:09:06).", "Review."},
			},
		},
	}

	got := formatSummaryText(MeetingMessageData{
		Summary: summary, BotUserID: "999", Timezone: time.FixedZone("ICT", 7*60*60),
		DetailURL: "https://mezon.ai/developers/transcript-calls/room-1",
		Participants: []orchestratorclient.Participant{
			{Identity: "123", Name: "Tina"}, {Identity: "456", Name: "Silent attendee"},
			{Identity: "999", Name: "Agent"}, {Identity: "123", Name: "Tina"},
		},
	})
	want := "BẢN TÓM TẮT CUỘC HỘI THOẠI\n\nThursday, Nov 26, 2026, 05:04 PM - 05:09 PM\n\n" +
		"Người tham gia\nCuộc họp có 2 người tham gia, diễn ra trong 5.40 phút.\n" +
		"- Tina: 2.70 phút (50.00%).\n- Silent attendee: 0.00 phút (0.00%).\n\n" +
		"Nội dung cuộc hội thoại\nContext\nDeployment approved.\n\nKey Discussions\n- Deployment.\n\n" +
		"BẢN DANH SÁCH CÔNG VIỆC\n\n- Tina\n1. Deploy Friday (17:09:06).\n2. Review.\n\n" +
		"Xem chi tiết:\nhttps://mezon.ai/developers/transcript-calls/room-1"
	if got != want {
		t.Fatalf("formatSummaryText() = %q, want %q", got, want)
	}
}

func TestActionItemNameFallbacks(t *testing.T) {
	got := formatActionItemGroups(map[string][]string{
		"123": {"Deploy."}, "456": {"Unknown."}, "789": {"Empty name."},
		"general": {"Team task."}, "empty": {" "},
	}, map[string]string{"123": "Tina", "789": ""})
	want := "- 456\n1. Unknown.\n\n- 789\n1. Empty name.\n\n- Tina\n1. Deploy.\n\n- general\n1. Team task."
	if got != want {
		t.Fatalf("got %q, want %q", got, want)
	}
}

func TestMeetingMessageEdgeCases(t *testing.T) {
	if formatSummaryText(MeetingMessageData{}) != "" {
		t.Fatal("nil summary generated message")
	}
	if formatSummaryText(MeetingMessageData{Summary: &orchestratorclient.RoomSummary{}}) != "" {
		t.Fatal("empty summary generated message")
	}
	for _, dates := range [][2]string{{"", ""}, {"bad", "bad"}, {"2026-11-26T10:09:00Z", "2026-11-26T10:04:00Z"}, {"2026-11-26T10:04:00Z", "2026-11-26T10:04:00Z"}} {
		got := formatSummaryText(MeetingMessageData{Summary: &orchestratorclient.RoomSummary{
			CreatedAt: dates[0], FinalizedAt: dates[1],
			SummaryData: orchestratorclient.MeetingSummary{Summary: "Done", ActionItems: map[string][]string{"general": {" "}}},
		}})
		if strings.Contains(got, "%") || strings.Contains(got, "NaN") || strings.Contains(got, "Inf") || strings.Contains(got, "BẢN DANH SÁCH") {
			t.Fatalf("unexpected content: %q", got)
		}
	}
}
