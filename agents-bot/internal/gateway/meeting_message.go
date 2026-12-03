package gateway

import (
	"fmt"
	"math"
	"strings"
	"time"

	"github.com/mezonai/mezon-call-translation/agents-bot/internal/orchestratorclient"
)

// MeetingMessageData combines summary/roster API results for a single DM.
type MeetingMessageData struct {
	Summary      *orchestratorclient.RoomSummary
	Participants []orchestratorclient.Participant
	BotUserID    string
	DetailURL    string
	Timezone     *time.Location
}

type MeetingContent struct {
	Embed []MeetingEmbed `json:"embed"`
}

type MeetingEmbed struct {
	Title       string       `json:"title"`
	Author      EmbedAuthor  `json:"author"`
	Description string       `json:"description,omitempty"`
	Fields      []EmbedField `json:"fields"`
}

type EmbedAuthor struct {
	Name string `json:"name"`
	URL  string `json:"url,omitempty"`
}

type EmbedField struct {
	Name   string `json:"name"`
	Value  string `json:"value"`
	Inline bool   `json:"inline"`
}

func normalizedMeetingText(text string) string {
	return strings.TrimSpace(strings.ReplaceAll(text, `\n`, "\n"))
}

func buildSummaryContent(data MeetingMessageData) *MeetingContent {
	if data.Summary == nil {
		return nil
	}
	summary := data.Summary
	names := make(map[string]string, len(data.Participants))
	ids := make([]string, 0, len(data.Participants))
	seen := make(map[string]bool)
	for _, participant := range data.Participants {
		id, name := strings.TrimSpace(participant.Identity), strings.TrimSpace(participant.Name)
		if id == "" {
			continue
		}
		if name != "" {
			names[id] = name
		}
		if id == data.BotUserID || seen[id] {
			continue
		}
		seen[id] = true
		ids = append(ids, id)
	}
	text := summaryContext(summary.SummaryData.Summary)
	if text == "" {
		return nil
	}
	embed := MeetingEmbed{
		Title: "BẢN TÓM TẮT CUỘC HỘI THOẠI",
		Author: EmbedAuthor{
			// Temporary display placeholders, not values returned by orchestrator.
			Name: "TÓM TẮT CUỘC HỘI THOẠI #1111 (🔊 2222 Room)",
			URL:  strings.TrimSpace(data.DetailURL),
		},
	}
	start, startErr := time.Parse(time.RFC3339Nano, summary.CreatedAt)
	end, endErr := time.Parse(time.RFC3339Nano, summary.FinalizedAt)
	validTimes := startErr == nil && endErr == nil && !end.Before(start)
	meetingSeconds := 0.0
	if validTimes {
		meetingSeconds = end.Sub(start).Seconds()
		location := data.Timezone
		if location == nil {
			location = time.UTC
		}
		start, end = start.In(location), end.In(location)
		endLayout := "03:04 PM"
		if start.Format("2006-01-02") != end.Format("2006-01-02") {
			endLayout = "Monday, Jan 02, 2006, 03:04 PM"
		}
		embed.Description = start.Format("Monday, Jan 02, 2006, 03:04 PM") + " - " + end.Format(endLayout)
	}
	durations := make(map[string]float64)
	for _, speech := range summary.SpeechDurations {
		if speech.DurationSeconds >= 0 && !math.IsNaN(speech.DurationSeconds) && !math.IsInf(speech.DurationSeconds, 0) {
			durations[strings.TrimSpace(speech.ParticipantIdentity)] += speech.DurationSeconds
		}
	}
	displayName := func(id string) string {
		if name := names[strings.TrimSpace(id)]; name != "" {
			return name
		}
		return id
	}
	intro := fmt.Sprintf("Cuộc họp có %d người tham gia", len(ids))
	if validTimes {
		intro += fmt.Sprintf(", diễn ra trong %.2f phút", meetingSeconds/60)
	}
	lines := []string{intro + "."}
	for _, id := range ids {
		seconds := durations[id]
		line := fmt.Sprintf("- %s: %.2f phút", displayName(id), seconds/60)
		if meetingSeconds > 0 {
			line += fmt.Sprintf(" (%.2f%%)", seconds/meetingSeconds*100)
		}
		lines = append(lines, line+".")
	}
	embed.Fields = []EmbedField{
		{Name: "Người tham gia", Value: strings.Join(lines, "\n"), Inline: false},
		{Name: "Nội dung cuộc hội thoại", Value: text, Inline: false},
	}
	if link := strings.TrimSpace(data.DetailURL); link != "" {
		embed.Fields = append(embed.Fields, EmbedField{Name: "Xem chi tiết:", Value: link, Inline: false})
	}
	return &MeetingContent{Embed: []MeetingEmbed{embed}}
}

// The backend stores Context and Key Discussions together in one string.
// Match section headings, not occurrences of those words inside a paragraph.
func summaryContext(text string) string {
	lines := strings.Split(strings.ReplaceAll(normalizedMeetingText(text), "\r\n", "\n"), "\n")
	start, end := 0, len(lines)
	for i, line := range lines {
		heading := strings.Trim(strings.TrimSpace(line), "#* :\t")
		if strings.EqualFold(heading, "Context") {
			start = i + 1
		}
		if strings.EqualFold(heading, "Key Discussions") {
			end = i
			break
		}
	}
	if start >= end {
		return ""
	}
	body := strings.TrimSpace(strings.Join(lines[start:end], "\n"))
	if body == "" {
		return ""
	}
	return "Context\n" + body
}
