package config

import (
	"strings"
	"testing"
)

func TestSummaryDMEnabled(t *testing.T) {
	t.Setenv("MEZON_BOT_ID", "test-bot")
	t.Setenv("MEZON_BOT_TOKEN", "test-secret")
	t.Setenv("GATEWAY_PORT", "8003")
	t.Setenv("MEETING_TIMEZONE", "Asia/Ho_Chi_Minh")
	t.Setenv("MEETING_DETAIL_BASE_URL", "https://example.com/room")
	for _, tc := range []struct {
		value   string
		want    bool
		invalid bool
	}{
		{value: "", want: false}, // Empty/unset uses the default.
		{value: "true", want: true},
		{value: "false", want: false},
		{value: "typo", invalid: true},
	} {
		t.Run(tc.value, func(t *testing.T) {
			t.Setenv("SUMMARY_DM_ENABLED", tc.value)
			cfg, err := FromEnv()
			if tc.invalid {
				if err == nil || !strings.Contains(err.Error(), "SUMMARY_DM_ENABLED") {
					t.Fatalf("expected flag validation error, got %v", err)
				}
				return
			}
			if err != nil || cfg.SummaryDMEnabled != tc.want {
				t.Fatalf("enabled=%v err=%v, want %v", cfg.SummaryDMEnabled, err, tc.want)
			}
		})
	}
}
