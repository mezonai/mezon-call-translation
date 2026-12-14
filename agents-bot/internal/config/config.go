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
	// Mezon API called outside the SDK. Empty means: send it to the node the
	// SDK REST client currently uses, following its failovers.
	MezonSystemAPIURL    string
	MeetingDetailBaseURL string
	MeetingTimezone      string
	SummaryDMMaxPerRoom  int // Recipients of one room sent to in parallel.
	SummaryDMMaxRooms    int // Rooms (summary DM tasks) processed in parallel.
	SummaryDMEnabled     bool
	MezonSendRate        int // SendSystemMessage requests per second.

	// Redis Stream consumer for summary DM tasks (shared Redis with orchestrator).
	RedisHost              string
	RedisPort              int
	RedisPassword          string
	RedisDB                int
	SummaryDMStreamKey     string
	SummaryDMConsumerGroup string
	SummaryDMConsumerName  string
	SummaryDMBlockTimeout  time.Duration
	SummaryDMClaimIdle     time.Duration
	SummaryDMMaxDeliveries int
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
		MezonSystemAPIURL:      getEnv("MEZON_SYSTEM_API_URL", ""),
		MeetingDetailBaseURL:   strings.TrimSpace(getEnv("MEETING_DETAIL_BASE_URL", "")),
		MeetingTimezone:        getEnv("MEETING_TIMEZONE", "Asia/Ho_Chi_Minh"),
		RedisHost:              getEnv("REDIS_HOST", "localhost"),
		RedisPassword:          getEnv("REDIS_PASSWORD", ""),
		SummaryDMStreamKey:     getEnv("SUMMARY_DM_STREAM_KEY", "summary_dm:stream"),
		SummaryDMConsumerGroup: getEnv("SUMMARY_DM_CONSUMER_GROUP", "agents-bot-summary-dm"),
		SummaryDMConsumerName:  getEnv("SUMMARY_DM_CONSUMER_NAME", defaultConsumerName()),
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
	cfg.MezonSendRate, err = strconv.Atoi(getEnv("SUMMARY_DM_RATE_PER_SEC", "80"))
	if err != nil || cfg.MezonSendRate < 1 {
		return Config{}, fmt.Errorf("config: SUMMARY_DM_RATE_PER_SEC must be a positive integer (requests per second)")
	}
	cfg.SummaryDMMaxPerRoom, err = strconv.Atoi(getEnv("SUMMARY_DM_MAX_PER_ROOM", "10"))
	if err != nil || cfg.SummaryDMMaxPerRoom < 1 {
		return Config{}, fmt.Errorf("config: SUMMARY_DM_MAX_PER_ROOM must be a positive integer")
	}
	cfg.SummaryDMMaxRooms, err = strconv.Atoi(getEnv("SUMMARY_DM_MAX_ROOMS", "10"))
	if err != nil || cfg.SummaryDMMaxRooms < 1 {
		return Config{}, fmt.Errorf("config: SUMMARY_DM_MAX_ROOMS must be a positive integer")
	}
	if _, err := time.LoadLocation(cfg.MeetingTimezone); err != nil {
		return Config{}, fmt.Errorf("config: invalid MEETING_TIMEZONE: %w", err)
	}
	redisPort, err := strconv.Atoi(getEnv("REDIS_PORT", "6379"))
	if err != nil || redisPort < 1 {
		return Config{}, fmt.Errorf("config: invalid REDIS_PORT")
	}
	cfg.RedisPort = redisPort
	redisDB, err := strconv.Atoi(getEnv("REDIS_DB", "0"))
	if err != nil || redisDB < 0 {
		return Config{}, fmt.Errorf("config: invalid REDIS_DB")
	}
	cfg.RedisDB = redisDB
	blockTimeoutMs, err := strconv.Atoi(getEnv("SUMMARY_DM_BLOCK_TIMEOUT_MS", "5000"))
	if err != nil || blockTimeoutMs < 100 {
		return Config{}, fmt.Errorf("config: SUMMARY_DM_BLOCK_TIMEOUT_MS must be >= 100")
	}
	cfg.SummaryDMBlockTimeout = time.Duration(blockTimeoutMs) * time.Millisecond
	claimIdleMs, err := strconv.Atoi(getEnv("SUMMARY_DM_CLAIM_IDLE_MS", "60000"))
	if err != nil || claimIdleMs < 1000 {
		return Config{}, fmt.Errorf("config: SUMMARY_DM_CLAIM_IDLE_MS must be >= 1000")
	}
	cfg.SummaryDMClaimIdle = time.Duration(claimIdleMs) * time.Millisecond
	maxDeliveries, err := strconv.Atoi(getEnv("SUMMARY_DM_MAX_DELIVERIES", "5"))
	if err != nil || maxDeliveries < 1 {
		return Config{}, fmt.Errorf("config: SUMMARY_DM_MAX_DELIVERIES must be a positive integer")
	}
	cfg.SummaryDMMaxDeliveries = maxDeliveries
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

func defaultConsumerName() string {
	host, err := os.Hostname()
	if err != nil || strings.TrimSpace(host) == "" {
		host = "unknown"
	}
	return fmt.Sprintf("agents-bot-%s-%d", host, os.Getpid())
}
