package gateway

import (
	"bytes"
	"encoding/json"
	"fmt"
	"strings"
	"unicode"

	mezon "github.com/quangledang23/mezon-sdk-go"
)

// Match the provided team's 4000-character application budget, measuring the
// entire serialized JSON in UTF-16 units like JavaScript JSON.stringify().length.
func encodeMeetingContent(content *MeetingContent) ([]byte, error) {
	if content == nil || len(content.Embed) != 1 || len(content.Embed[0].Fields) < 2 {
		return nil, fmt.Errorf("send summary DM: meeting embed is empty or incomplete")
	}
	// Don't mutate the card reused for the other recipients.
	card := content.Embed[0]
	card.Fields = append([]EmbedField(nil), card.Fields...)
	copyContent := MeetingContent{Embed: []MeetingEmbed{card}, Components: content.Components}
	marshal := func() ([]byte, error) {
		var buf bytes.Buffer
		encoder := json.NewEncoder(&buf)
		encoder.SetEscapeHTML(false)
		if err := encoder.Encode(copyContent); err != nil {
			return nil, err
		}
		return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), nil
	}
	const limit = 4000
	encoded, err := marshal()
	if err != nil {
		return nil, err
	}
	if mezon.UTF16Len(string(encoded)) <= limit {
		return encoded, nil
	}

	// Shorten the summary paragraph only, preserving statistics and the detail button.
	original := []rune(card.Fields[1].Value)
	left, right, best := 0, len(original), -1
	for left <= right {
		middle := (left + right) / 2
		copyContent.Embed[0].Fields[1].Value = strings.TrimSpace(string(original[:middle])) + " ..."
		encoded, err = marshal()
		if err != nil {
			return nil, err
		}
		if mezon.UTF16Len(string(encoded)) <= limit {
			best = middle
			left = middle + 1
		} else {
			right = middle - 1
		}
	}
	if best < 0 {
		return nil, fmt.Errorf("send summary DM: embed metadata exceeds %d UTF-16 units", limit)
	}
	// Prefer a whole-word boundary without breaking Unicode characters.
	cut := best
	if cut < len(original) && !unicode.IsSpace(original[cut]) {
		for i := cut - 1; i >= 0; i-- {
			if unicode.IsSpace(original[i]) {
				cut = i
				break
			}
		}
	}
	copyContent.Embed[0].Fields[1].Value = strings.TrimSpace(string(original[:cut])) + " ..."
	return marshal()
}
