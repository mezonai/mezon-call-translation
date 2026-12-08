// Package config loads the agents-bot runtime parameters from environment
// variables. The gateway runs as a standalone long-lived service (one
// instance per deployment), not a per-room subprocess like agent.
package config

import (
	"fmt"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
	_ "time/tzdata"
)

type Config struct {
	// Mezon bot credentials
	BotID    string
	BotToken string

	// Mezon server connection
	MezonHost        string
	MezonPort        string
	MezonUseSSL      bool
	MezonTLSInsecure bool // skip TLS verify for dev self-signed certs

	// HTTP server
	GatewayPort int

	// Orchestrator connection (for forwarding chat)
	OrchestratorBaseURL string
	InternalAPISecret   string

	// Post-meeting summary DM delivery. SendSystemMessage is an HTTP-only
	// Mezon API, so its base URL is separate from the SDK gateway address.
	MezonSystemAPIURL    string
	MeetingDetailBaseURL string
	MeetingTimezone      string
	SummaryDMEnabled     bool
	MezonSendRate        int // SendSystemMessage requests per second.
}

func FromEnv() (Config, error) {
	cfg := Config{
		BotID:                requireEnv("MEZON_BOT_ID"),
		BotToken:             requireEnv("MEZON_BOT_TOKEN"),
		MezonHost:            getEnv("MEZON_HOST", ""),
		MezonPort:            getEnv("MEZON_PORT", ""),
		MezonTLSInsecure:     getEnv("MEZON_TLS_INSECURE", "") == "true",
		OrchestratorBaseURL:  getEnv("ORCHESTRATOR_BASE_URL", "http://localhost:8002"),
		InternalAPISecret:    getEnv("INTERNAL_API_SECRET", ""),
		MezonSystemAPIURL:    getEnv("MEZON_SYSTEM_API_URL", "http://127.0.0.1:7350"),
		MeetingDetailBaseURL: strings.TrimSpace(getEnv("MEETING_DETAIL_BASE_URL", "")),
		MeetingTimezone:      getEnv("MEETING_TIMEZONE", "Asia/Ho_Chi_Minh"),
	}

	if cfg.BotID == "" {
		return Config{}, fmt.Errorf("config: MEZON_BOT_ID is required")
	}
	if cfg.BotToken == "" {
		return Config{}, fmt.Errorf("config: MEZON_BOT_TOKEN is required")
	}

	sslStr := getEnv("MEZON_USE_SSL", "true")
	cfg.MezonUseSSL = sslStr != "false"

	port, err := strconv.Atoi(getEnv("GATEWAY_PORT", "8003"))
	if err != nil {
		return Config{}, fmt.Errorf("config: invalid GATEWAY_PORT: %w", err)
	}
	cfg.GatewayPort = port
	enabled, err := strconv.ParseBool(getEnv("SUMMARY_DM_ENABLED", "false"))
	if err != nil {
		return Config{}, fmt.Errorf("config: invalid SUMMARY_DM_ENABLED: %w", err)
	}
	cfg.SummaryDMEnabled = enabled
	cfg.MezonSendRate, err = strconv.Atoi(getEnv("SUMMARY_DM_RATE_PER_SEC", "100"))
	if err != nil || cfg.MezonSendRate < 1 {
		return Config{}, fmt.Errorf("config: SUMMARY_DM_RATE_PER_SEC must be a positive integer (requests per second)")
	}
	if _, err := time.LoadLocation(cfg.MeetingTimezone); err != nil {
		return Config{}, fmt.Errorf("config: invalid MEETING_TIMEZONE: %w", err)
	}
	if cfg.SummaryDMEnabled {
		if strings.TrimSpace(cfg.InternalAPISecret) == "" {
			return Config{}, fmt.Errorf("config: INTERNAL_API_SECRET is required when SUMMARY_DM_ENABLED=true")
		}
		if cfg.MeetingDetailBaseURL == "" {
			return Config{}, fmt.Errorf("config: MEETING_DETAIL_BASE_URL is required when SUMMARY_DM_ENABLED=true")
		}
		detailURL, err := url.Parse(cfg.MeetingDetailBaseURL)
		if err != nil || detailURL.Hostname() == "" || (detailURL.Scheme != "http" && detailURL.Scheme != "https") {
			return Config{}, fmt.Errorf("config: MEETING_DETAIL_BASE_URL must be an HTTP(S) URL with a hostname")
		}
	}

	return cfg, nil
}

func getEnv(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func requireEnv(key string) string {
	return os.Getenv(key)
}
