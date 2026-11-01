package main

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	collector "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/proto"
)

// Exercise main in a separate process: Fatal/os.Exit inside database startup
// used to skip Run's deferred shutdown and discard the queued dependency span.
func TestStartupFailureFlushesTelemetry(t *testing.T) {
	if os.Getenv("RESERVATION_STARTUP_TEST_PROCESS") == "1" {
		main()
		return
	}
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	// A listener that never speaks MongoDB forces a short selection timeout
	// without contacting an existing database or relying on a free fixed port.
	unavailable, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	address := unavailable.Addr().String()
	t.Cleanup(func() {
		if err := unavailable.Close(); err != nil {
			t.Errorf("close unavailable MongoDB listener: %v", err)
		}
	})
	for _, tc := range []struct {
		name, address, operation string
	}{
		{"seed", address + "/?serverSelectionTimeoutMS=50&connectTimeoutMS=25", "seed_reservations"},
		{"client", "127.0.0.1:invalid-port", "mongodb_reservation_connect"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			received := make(chan *collector.ExportTraceServiceRequest, 4)
			receiver := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/v1/traces" {
					t.Errorf("unexpected OTLP path: %s", r.URL.Path)
				}
				body, err := io.ReadAll(r.Body)
				if err != nil {
					t.Error(err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				message := new(collector.ExportTraceServiceRequest)
				if err := proto.Unmarshal(body, message); err != nil {
					t.Error(err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				received <- message
				w.Header().Set("Content-Type", "application/x-protobuf")
			}))
			defer receiver.Close()
			directory := t.TempDir()
			config, err := json.Marshal(map[string]string{"ReserveMongoAddress": tc.address})
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(directory, "config.json"), config, 0600); err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			command := exec.CommandContext(ctx, executable, "-test.run=^TestStartupFailureFlushesTelemetry$")
			command.Dir = directory
			command.Env = append(os.Environ(),
				"RESERVATION_STARTUP_TEST_PROCESS=1", "LOG_LEVEL=info",
				"METRICS_LISTEN_ADDRESS=127.0.0.1:0", "OTEL_SDK_DISABLED=false",
				"OTEL_RESOURCE_ATTRIBUTES=", "OTEL_SERVICE_NAME=reservation",
				"OTEL_TRACES_EXPORTER=otlp", "OTEL_TRACES_SAMPLER=always_on",
				"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf",
				"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="+receiver.URL+"/v1/traces",
				"OTEL_EXPORTER_OTLP_HEADERS=", "OTEL_EXPORTER_OTLP_TRACES_HEADERS=",
			)
			output, err := command.CombinedOutput()
			var exit *exec.ExitError
			if !errors.As(err, &exit) || exit.ExitCode() != 1 || ctx.Err() != nil {
				t.Fatalf("startup should return exit 1 within its deadline: %v\n%s", err, output)
			}
			var dependency map[string]any
			stopped, exited := false, false
			for _, line := range bytes.Split(bytes.TrimSpace(output), []byte("\n")) {
				var event map[string]any
				if err := json.Unmarshal(line, &event); err != nil {
					t.Fatalf("startup emitted a non-JSON log: %s", line)
				}
				switch event["event"] {
				case "dependency.failed":
					dependency = event
				case "service.stopped":
					stopped = true
				case "service.exit":
					exited = stopped
				case "telemetry.export.failed", "telemetry.shutdown.failed":
					t.Fatalf("failed to preserve telemetry: %s", line)
				}
			}
			if dependency == nil || dependency["operation"] != tc.operation || !stopped || !exited {
				t.Fatalf("missing dependency failure or orderly lifecycle events:\n%s", output)
			}
			select {
			case message := <-received:
				for _, resource := range message.ResourceSpans {
					for _, scope := range resource.ScopeSpans {
						for _, span := range scope.Spans {
							if span.Name == "mongodb_reservation_seed" && span.Status.GetCode() == tracepb.Status_STATUS_CODE_ERROR &&
								dependency["trace_id"] == hex.EncodeToString(span.TraceId) && dependency["span_id"] == hex.EncodeToString(span.SpanId) {
								return
							}
						}
					}
				}
				t.Fatalf("exported spans did not contain the correlated startup failure: %v", message)
			default:
				t.Fatalf("process exited without exporting its startup failure span:\n%s", output)
			}
		})
	}
}
