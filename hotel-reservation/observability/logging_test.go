package observability

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/rs/zerolog"
	"github.com/rs/zerolog/log"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	health "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

type logBuffer struct {
	mu sync.Mutex
	bytes.Buffer
}

func (b *logBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.Buffer.Write(p)
}

func (b *logBuffer) snapshot() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.String()
}

func captureLogs(t *testing.T) *logBuffer {
	t.Helper()
	previous, level := log.Logger, zerolog.GlobalLevel()
	output := new(logBuffer)
	log.Logger = NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "test-service")))
	zerolog.SetGlobalLevel(zerolog.InfoLevel)
	t.Cleanup(func() { log.Logger = previous; zerolog.SetGlobalLevel(level) })
	return output
}

func logRecords(t *testing.T, raw string) []map[string]any {
	t.Helper()
	var records []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
		if line == "" {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatalf("invalid JSON log: %v: %s", err, line)
		}
		records = append(records, record)
	}
	return records
}

func TestJSONLoggerIdentityUTCAndConcurrentWrites(t *testing.T) {
	output := new(bytes.Buffer) // Deliberately not concurrency safe: NewLogger must serialize writes.
	res := resource.NewSchemaless(
		attribute.String("service.name", "reservation"), attribute.String("service.namespace", "hotel-reservation"),
		attribute.String("service.version", "test-version"), attribute.String("service.instance.id", "instance-1"),
		attribute.String("deployment.environment.name", "test"), attribute.String("host.name", "test-host"),
	)
	logger := NewLogger(output, res)
	var workers sync.WaitGroup
	for i := 0; i < 30; i++ {
		workers.Add(1)
		go func() { defer workers.Done(); logger.Info().Str("event", "test.event").Msg("message with\nnewline") }()
	}
	workers.Wait()
	records := logRecords(t, output.String())
	if len(records) != 30 {
		t.Fatalf("records=%d", len(records))
	}
	for _, record := range records {
		for _, attr := range res.Attributes() {
			if record[string(attr.Key)] != attr.Value.AsString() {
				t.Errorf("identity missing: %s", attr.Key)
			}
		}
		stamp, ok := record["timestamp"].(string)
		if _, err := time.Parse(time.RFC3339Nano, stamp); !ok || err != nil || !strings.HasSuffix(stamp, "Z") {
			t.Errorf("timestamp must be UTC RFC3339: %v", record["timestamp"])
		}
		if record["trace_id"] != nil || record["span_id"] != nil {
			t.Fatal("background event invented trace IDs")
		}
	}
}

func TestLoggerUsesCurrentSpanEvenWhenUnsampled(t *testing.T) {
	output := new(bytes.Buffer)
	base := NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "scoped")))
	provider := sdktrace.NewTracerProvider(sdktrace.WithSampler(sdktrace.NeverSample()))
	defer func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	ctx, parent := provider.Tracer(Scope).Start(base.WithContext(context.Background()), "request")
	defer parent.End()
	childCtx, child := provider.Tracer(Scope).Start(ctx, "dependency")
	defer child.End()
	for _, current := range []context.Context{ctx, childCtx, base.WithContext(context.Background())} {
		logger := Logger(current)
		logger.Info().Msg("event")
	}
	records := logRecords(t, output.String())
	for i, span := range []trace.Span{parent, child} {
		if records[i]["service.name"] != "scoped" || records[i]["trace_id"] != span.SpanContext().TraceID().String() || records[i]["span_id"] != span.SpanContext().SpanID().String() {
			t.Fatalf("wrong span correlation: %v", records[i])
		}
	}
	if records[2]["trace_id"] != nil || records[2]["span_id"] != nil {
		t.Fatal("span context leaked into a later background log")
	}
}

func TestHTTPCompletionLogs(t *testing.T) {
	output := captureLogs(t)
	exporter := tracetest.NewInMemoryExporter()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
	defer func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	for _, tc := range []struct {
		code                      int
		level, outcome, errorType string
	}{
		{200, "info", "success", ""}, {401, "warn", "rejected", "unauthenticated"},
		{409, "warn", "rejected", "conflict"}, {503, "error", "error", "unavailable"},
		{504, "error", "error", "timeout"},
	} {
		t.Run(fmt.Sprint(tc.code), func(t *testing.T) {
			handler := HTTPHandler(provider, "/hotels/{id}", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				if string(body) != "body-secret" || r.URL.Query().Get("password") != "query-secret" {
					t.Error("middleware changed application input")
				}
				w.WriteHeader(tc.code)
				if _, err := w.Write([]byte("response-secret")); err != nil {
					t.Error(err)
				}
			}))
			req := httptest.NewRequest("POST", "http://example.test/hotels/path-secret?password=query-secret", strings.NewReader("body-secret"))
			req.Header.Set("Authorization", "Bearer header-secret")
			req.Header.Set("traceparent", "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01")
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, req)
			if response.Code != tc.code || response.Body.String() != "response-secret" {
				t.Fatal("middleware changed response")
			}
			records := logRecords(t, output.snapshot())
			record := records[len(records)-1]
			for key, want := range map[string]any{
				"event": "http.request.completed", "operation": "POST /hotels/{id}", "http.route": "/hotels/{id}",
				"level": tc.level, "outcome": tc.outcome, "http.response.status_code": float64(tc.code),
				"trace_id": "0123456789abcdef0123456789abcdef",
			} {
				if record[key] != want {
					t.Errorf("%s=%v want %v", key, record[key], want)
				}
			}
			if tc.errorType == "" && record["error.type"] != nil || tc.errorType != "" && record["error.type"] != tc.errorType {
				t.Errorf("wrong error classification: %v", record)
			}
			spans := exporter.GetSpans()
			if record["span_id"] != spans[len(spans)-1].SpanContext.SpanID().String() {
				t.Fatal("completion log must identify HTTP server span")
			}
			if duration, ok := record["duration_ms"].(float64); !ok || duration < 0 {
				t.Fatal("missing duration")
			}
		})
	}
	if strings.Contains(output.snapshot(), "secret") {
		t.Fatal("sensitive data leaked into completion logs")
	}
	if got := len(logRecords(t, output.snapshot())); got != 5 {
		t.Fatalf("expected one log per request, got %d", got)
	}
}

func TestHTTPAbortLogsWithoutSwallowingPanic(t *testing.T) {
	output := captureLogs(t)
	handler := HTTPHandler(nil, "/panic", http.HandlerFunc(func(http.ResponseWriter, *http.Request) { panic("panic-secret") }))
	func() {
		defer func() {
			if got := recover(); got != "panic-secret" {
				t.Errorf("panic changed: %v", got)
			}
		}()
		handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest("GET", "/panic", nil))
		t.Error("middleware swallowed panic")
	}()
	records := logRecords(t, output.snapshot())
	if len(records) != 1 || records[0]["handler.aborted"] != true || records[0]["level"] != "error" || records[0]["http.response.status_code"] != nil {
		t.Fatalf("incorrect aborted completion: %v", records)
	}
	if strings.Contains(output.snapshot(), "panic-secret") {
		t.Fatal("panic contents leaked")
	}
}

type loggingHealthServer struct {
	health.UnimplementedHealthServer
}

func (loggingHealthServer) Check(_ context.Context, req *health.HealthCheckRequest) (*health.HealthCheckResponse, error) {
	switch req.Service {
	case "success":
		return &health.HealthCheckResponse{Status: health.HealthCheckResponse_SERVING}, nil
	case "rejected":
		return nil, status.Error(codes.Unauthenticated, "error-secret")
	case "canceled":
		return nil, status.Error(codes.Canceled, "error-secret")
	default:
		return nil, status.Error(codes.DeadlineExceeded, "error-secret")
	}
}

func (loggingHealthServer) Watch(_ *health.HealthCheckRequest, stream health.Health_WatchServer) error {
	if err := stream.Send(&health.HealthCheckResponse{Status: health.HealthCheckResponse_SERVING}); err != nil {
		return err
	}
	return status.Error(codes.Unavailable, "stream-secret")
}

func TestGRPCUnaryAndStreamCompletionLogs(t *testing.T) {
	output := captureLogs(t)
	exporter := tracetest.NewInMemoryExporter()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
	defer func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(GRPCServerOption(provider))
	health.RegisterHealthServer(server, loggingHealthServer{})
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
			t.Errorf("serve gRPC: %v", err)
		}
	}()
	defer func() { server.Stop(); <-stopped }()
	conn, err := grpc.NewClient(listener.Addr().String(),
		grpc.WithTransportCredentials(insecure.NewCredentials()), GRPCClientOption(provider))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := conn.Close(); err != nil {
			t.Error(err)
		}
	}()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	ctx = metadata.NewOutgoingContext(ctx, metadata.Pairs("authorization", "metadata-secret"))
	client := health.NewHealthClient(conn)
	for _, service := range []string{"success", "rejected", "canceled", "timeout"} {
		_, err := client.Check(ctx, &health.HealthCheckRequest{Service: service})
		if service == "success" && err != nil {
			t.Fatal(err)
		}
	}
	stream, err := client.Watch(ctx, &health.HealthCheckRequest{Service: "payload-secret"})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := stream.Recv(); err != nil {
		t.Fatal(err)
	}
	if _, err := stream.Recv(); status.Code(err) != codes.Unavailable {
		t.Fatalf("stream result=%v", err)
	}
	// End events can follow the response on the server goroutine.
	for len(exporter.GetSpans()) < 10 && ctx.Err() == nil {
		time.Sleep(time.Millisecond)
	}
	if ctx.Err() != nil {
		t.Fatal("RPC spans did not complete")
	}
	records := logRecords(t, output.snapshot())
	if len(records) != 5 {
		t.Fatalf("expected one server completion per RPC, got %d", len(records))
	}
	byCode := map[float64]map[string]any{}
	for _, record := range records {
		if record["event"] != "rpc.server.completed" || record["rpc.service"] != "grpc.health.v1.Health" || record["rpc.system"] != "grpc" {
			t.Fatalf("wrong RPC fields: %v", record)
		}
		matched := false
		for _, span := range exporter.GetSpans() {
			if span.SpanKind == trace.SpanKindServer && record["span_id"] == span.SpanContext.SpanID().String() && record["trace_id"] == span.SpanContext.TraceID().String() {
				matched = true
			}
		}
		if !matched {
			t.Fatal("RPC log not correlated with server span")
		}
		if duration, ok := record["duration_ms"].(float64); !ok || duration < 0 {
			t.Fatal("missing RPC duration")
		}
		byCode[record["rpc.grpc.status_code"].(float64)] = record
	}
	for code, expected := range map[codes.Code][]string{
		codes.OK: {"info", "success", ""}, codes.Unauthenticated: {"warn", "rejected", "unauthenticated"},
		codes.Canceled: {"info", "canceled", "canceled"}, codes.DeadlineExceeded: {"error", "error", "timeout"},
		codes.Unavailable: {"error", "error", "unavailable"},
	} {
		record := byCode[float64(code)]
		if record["level"] != expected[0] || record["outcome"] != expected[1] || expected[2] != "" && record["error.type"] != expected[2] {
			t.Errorf("wrong result for %s: %v", code, record)
		}
	}
	if byCode[float64(codes.Unavailable)]["rpc.method"] != "Watch" {
		t.Fatal("stream method missing")
	}
	if strings.Contains(output.snapshot(), "secret") {
		t.Fatal("RPC payload, metadata or status message leaked")
	}
}
