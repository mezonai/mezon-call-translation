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
	t.Setenv("INTERNAL_API_SECRET", "test-internal-key")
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

func TestSummaryDMRequiresInternalAPISecret(t *testing.T) {
	t.Setenv("MEZON_BOT_ID", "test-bot")
	t.Setenv("MEZON_BOT_TOKEN", "test-secret")
	t.Setenv("MEETING_DETAIL_BASE_URL", "https://example.com/room")
	t.Setenv("INTERNAL_API_SECRET", "")
	t.Setenv("SUMMARY_DM_ENABLED", "false")
	if _, err := FromEnv(); err != nil {
		t.Fatalf("disabled summary DMs should start without a key: %v", err)
	}
	t.Setenv("SUMMARY_DM_ENABLED", "true")
	for _, secret := range []string{"", "  "} {
		t.Setenv("INTERNAL_API_SECRET", secret)
		if _, err := FromEnv(); err == nil || !strings.Contains(err.Error(), "INTERNAL_API_SECRET") {
			t.Fatalf("expected missing internal API key error, got %v", err)
		}
	}
}

func TestMezonSendRate(t *testing.T) {
	t.Setenv("MEZON_BOT_ID", "test-bot")
	t.Setenv("MEZON_BOT_TOKEN", "test-secret")
	t.Setenv("SUMMARY_DM_ENABLED", "false")
	for _, tc := range []struct {
		value string
		want  int
	}{
		{"", 80}, {"25", 25}, {"1", 1}, {"0", 0}, {"-1", 0}, {"invalid", 0},
	} {
		t.Run(tc.value, func(t *testing.T) {
			t.Setenv("SUMMARY_DM_RATE_PER_SEC", tc.value)
			cfg, err := FromEnv()
			if tc.want == 0 {
				if err == nil || !strings.Contains(err.Error(), "SUMMARY_DM_RATE_PER_SEC") {
					t.Fatalf("expected rate validation error, got %v", err)
				}
				return
			}
			if err != nil || cfg.MezonSendRate != tc.want {
				t.Fatalf("rate=%d err=%v, want %d", cfg.MezonSendRate, err, tc.want)
			}
		})
	}
}

func TestSummaryDMMaxPerRoom(t *testing.T) {
	t.Setenv("MEZON_BOT_ID", "test-bot")
	t.Setenv("MEZON_BOT_TOKEN", "test-secret")
	t.Setenv("SUMMARY_DM_ENABLED", "false")
	for _, tc := range []struct {
		value string
		want  int
	}{
		{"", 10}, {"25", 25}, {"1", 1}, {"0", 0}, {"-1", 0}, {"invalid", 0},
	} {
		t.Run(tc.value, func(t *testing.T) {
			t.Setenv("SUMMARY_DM_MAX_PER_ROOM", tc.value)
			cfg, err := FromEnv()
			if tc.want == 0 {
				if err == nil || !strings.Contains(err.Error(), "SUMMARY_DM_MAX_PER_ROOM") {
					t.Fatalf("expected validation error, got %v", err)
				}
				return
			}
			if err != nil || cfg.SummaryDMMaxPerRoom != tc.want {
				t.Fatalf("max per room=%d err=%v, want %d", cfg.SummaryDMMaxPerRoom, err, tc.want)
			}
		})
	}
}

func TestSummaryDMMaxRooms(t *testing.T) {
	t.Setenv("MEZON_BOT_ID", "test-bot")
	t.Setenv("MEZON_BOT_TOKEN", "test-secret")
	t.Setenv("SUMMARY_DM_ENABLED", "false")
	for _, tc := range []struct {
		value string
		want  int
	}{
		{"", 10}, {"25", 25}, {"1", 1}, {"0", 0}, {"-1", 0}, {"invalid", 0},
	} {
		t.Run(tc.value, func(t *testing.T) {
			t.Setenv("SUMMARY_DM_MAX_ROOMS", tc.value)
			cfg, err := FromEnv()
			if tc.want == 0 {
				if err == nil || !strings.Contains(err.Error(), "SUMMARY_DM_MAX_ROOMS") {
					t.Fatalf("expected validation error, got %v", err)
				}
				return
			}
			if err != nil || cfg.SummaryDMMaxRooms != tc.want {
				t.Fatalf("max rooms=%d err=%v, want %d", cfg.SummaryDMMaxRooms, err, tc.want)
			}
		})
	}
}

func TestMeetingDetailURL(t *testing.T) {
	t.Setenv("MEZON_BOT_ID", "test-bot")
	t.Setenv("MEZON_BOT_TOKEN", "test-secret")
	t.Setenv("INTERNAL_API_SECRET", "test-internal-key")
	t.Setenv("GATEWAY_PORT", "8003")
	t.Setenv("MEETING_TIMEZONE", "Asia/Ho_Chi_Minh")
	for _, tc := range []struct {
		name, enabled, url string
		wantError          bool
	}{
		{name: "disabled without URL", enabled: "false"},
		{name: "disabled ignores placeholder", enabled: "false", url: "https://<frontend-host>/room"},
		{name: "enabled without URL", enabled: "true", wantError: true},
		{name: "enabled blank URL", enabled: "true", url: "  ", wantError: true},
		{name: "relative URL", enabled: "true", url: "/room", wantError: true},
		{name: "wrong scheme", enabled: "true", url: "ftp://example.com/room", wantError: true},
		{name: "missing hostname", enabled: "true", url: "https:///room", wantError: true},
		{name: "valid HTTPS", enabled: "true", url: "https://example.com/room"},
		{name: "valid HTTP", enabled: "true", url: "http://frontend.example:3000/room"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("SUMMARY_DM_ENABLED", tc.enabled)
			t.Setenv("MEETING_DETAIL_BASE_URL", tc.url)
			cfg, err := FromEnv()
			if tc.wantError {
				if err == nil || !strings.Contains(err.Error(), "MEETING_DETAIL_BASE_URL") {
					t.Fatalf("expected URL error, got %v", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if cfg.MeetingDetailBaseURL != strings.TrimSpace(tc.url) {
				t.Fatalf("unexpected URL %q", cfg.MeetingDetailBaseURL)
			}
		})
	}
}
