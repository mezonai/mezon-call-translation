module github.com/mezonai/mezon-call-translation/agents-bot

go 1.26.4

require (
	github.com/joho/godotenv v1.5.1
	github.com/quangledang23/mezon-sdk-go v0.4.1
	github.com/redis/go-redis/v9 v9.24.1
	golang.org/x/time v0.14.0
	google.golang.org/protobuf v1.36.11
)

require (
	github.com/cespare/xxhash/v2 v2.3.0 // indirect
	github.com/gorilla/websocket v1.5.3 // indirect
	go.uber.org/atomic v1.12.0 // indirect
	golang.org/x/sys v0.50.0 // indirect
)

replace github.com/quangledang23/mezon-sdk-go => github.com/hoangdo-nccplus/mezon-sdk-go v0.0.0-20261214092502-3b7addd955ef
