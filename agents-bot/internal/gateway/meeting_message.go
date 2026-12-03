package gateway

import (
	"fmt"
	"math"
	"sort"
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

func normalizedMeetingText(text string) string {
	return strings.TrimSpace(strings.ReplaceAll(text, `\n`, "\n"))
}

func formatSummaryText(data MeetingMessageData) string {
	if data.Summary == nil {
		return ""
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
	text := normalizedMeetingText(summary.SummaryData.Summary)
	actions := formatActionItemGroups(summary.SummaryData.ActionItems, names)
	if text == "" && actions == "" {
		return ""
	}
	parts := []string{"BẢN TÓM TẮT CUỘC HỘI THOẠI"}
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
		parts = append(parts, start.Format("Monday, Jan 02, 2006, 03:04 PM")+" - "+end.Format(endLayout))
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
	lines := []string{"Người tham gia", intro + "."}
	for _, id := range ids {
		seconds := durations[id]
		line := fmt.Sprintf("- %s: %.2f phút", displayName(id), seconds/60)
		if meetingSeconds > 0 {
			line += fmt.Sprintf(" (%.2f%%)", seconds/meetingSeconds*100)
		}
		lines = append(lines, line+".")
	}
	parts = append(parts, strings.Join(lines, "\n"))
	if text != "" {
		parts = append(parts, "Nội dung cuộc hội thoại\n"+text)
	}
	if actions != "" {
		parts = append(parts, "BẢN DANH SÁCH CÔNG VIỆC\n\n"+actions)
	}
	if link := strings.TrimSpace(data.DetailURL); link != "" {
		parts = append(parts, "Xem chi tiết:\n"+link)
	}
	return strings.Join(parts, "\n\n")
}

func formatActionItemGroups(actionItems map[string][]string, names map[string]string) string {
	displayName := func(owner string) string {
		if name := names[strings.TrimSpace(owner)]; name != "" {
			return name
		}
		return owner // Preserve unknown IDs and labels such as "general".
	}
	owners := make([]string, 0, len(actionItems))
	for owner := range actionItems {
		owners = append(owners, owner)
	}
	sort.Slice(owners, func(i, j int) bool {
		left, right := displayName(owners[i]), displayName(owners[j])
		if left == right {
			return owners[i] < owners[j]
		}
		return left < right
	})
	groups := make([]string, 0, len(owners))
	for _, owner := range owners {
		tasks := make([]string, 0, len(actionItems[owner]))
		for _, task := range actionItems[owner] {
			if task = normalizedMeetingText(task); task != "" {
				tasks = append(tasks, fmt.Sprintf("%d. %s", len(tasks)+1, task))
			}
		}
		if len(tasks) > 0 {
			groups = append(groups, "- "+displayName(owner)+"\n"+strings.Join(tasks, "\n"))
		}
	}
	return strings.Join(groups, "\n\n")
}
