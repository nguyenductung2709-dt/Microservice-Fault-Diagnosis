package user

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/user/proto"
	"github.com/rs/zerolog/log"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type userLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *userLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}

func (b *userLogBuffer) snapshot() string { b.Lock(); defer b.Unlock(); return b.String() }

func userLogging(t *testing.T) (*userLogBuffer, *sdktrace.TracerProvider, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(userLogBuffer)
	previous, previousProvider := log.Logger, otel.GetTracerProvider()
	log.Logger = observability.NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "user")))
	exporter := tracetest.NewInMemoryExporter()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
	otel.SetTracerProvider(provider)
	t.Cleanup(func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
		log.Logger = previous
		otel.SetTracerProvider(previousProvider)
	})
	return output, provider, exporter
}

func userRecords(t *testing.T, output *userLogBuffer) []map[string]any {
	t.Helper()
	raw := output.snapshot()
	hash := fmt.Sprintf("%x", sha256.Sum256([]byte("private-password")))
	if strings.Contains(raw, "private-") || strings.Contains(raw, hash) {
		t.Fatal("username, password, credential hash or raw database error leaked")
	}
	var records []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
		if line == "" {
			continue
		}
		var r map[string]any
		if err := json.Unmarshal([]byte(line), &r); err != nil {
			t.Fatal(err)
		}
		if r["service.name"] != "user" || r["trace_id"] == nil || r["span_id"] == nil {
			t.Fatalf("missing identity/correlation: %v", r)
		}
		if duration, ok := r["duration_ms"].(float64); !ok || duration < 0 {
			t.Fatalf("missing duration: %v", r)
		}
		if _, err := time.Parse(time.RFC3339Nano, r["timestamp"].(string)); err != nil {
			t.Fatal(err)
		}
		records = append(records, r)
	}
	return records
}

func TestAuthenticationLoggingOverGRPC(t *testing.T) {
	for _, tc := range []struct {
		name, username, password, event, level, outcome string
		uninitialized                                   bool
		correct                                         bool
		code                                            codes.Code
	}{
		{"accepted", "private-user", "private-password", "authentication.accepted", "info", "success", false, true, codes.OK},
		{"wrong_password", "private-user", "private-wrong", "authentication.rejected", "warn", "rejected", false, false, codes.OK},
		{"unknown_user", "private-unknown", "private-password", "authentication.rejected", "warn", "rejected", false, false, codes.OK},
		{"missing_credentials", "", "", "authentication.rejected", "warn", "rejected", false, false, codes.OK},
		{"data_unavailable", "private-user", "private-password", "authentication.failed", "error", "error", true, false, codes.Unavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			output, provider, exporter := userLogging(t)
			s := &Server{users: map[string]string{"private-user": fmt.Sprintf("%x", sha256.Sum256([]byte("private-password")))}}
			if tc.uninitialized {
				s.users = nil
			}
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			server := grpc.NewServer(observability.GRPCServerOption(provider))
			pb.RegisterUserServer(server, s)
			stopped := make(chan struct{})
			go func() {
				defer close(stopped)
				if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
					t.Errorf("serve gRPC: %v", err)
				}
			}()
			t.Cleanup(func() { server.Stop(); <-stopped })
			conn, err := dialer.Dial(listener.Addr().String(), dialer.WithTracerProvider(provider))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				if err := conn.Close(); err != nil {
					t.Error(err)
				}
			})
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			result, err := pb.NewUserClient(conn).CheckUser(ctx, &pb.Request{Username: tc.username, Password: tc.password})
			if status.Code(err) != tc.code || (tc.code == codes.OK && (result == nil || result.Correct != tc.correct)) {
				t.Fatalf("unexpected authentication result/code: correct=%v code=%v", result.GetCorrect(), status.Code(err))
			}
			// Wait for the server completion and span end, which can follow delivery.
			deadline := time.Now().Add(3 * time.Second)
			for time.Now().Before(deadline) {
				ended := false
				for _, span := range exporter.GetSpans() {
					ended = ended || span.SpanKind == trace.SpanKindServer
				}
				if ended && strings.Contains(output.snapshot(), "rpc.server.completed") {
					break
				}
				time.Sleep(time.Millisecond)
			}
			records := userRecords(t, output)
			if len(records) != 2 {
				t.Fatalf("want authentication and RPC completion logs: %v", records)
			}
			r := records[0]
			if r["event"] != tc.event || r["level"] != tc.level || r["outcome"] != tc.outcome || r["operation"] != "check_user" {
				t.Fatal(r)
			}
			if tc.uninitialized && r["error.type"] != "unavailable" {
				t.Fatal(r)
			}
			if !tc.uninitialized && r["error.type"] != nil {
				t.Fatalf("normal authentication result marked as system failure: %v", r)
			}
			matched := false
			for _, span := range exporter.GetSpans() {
				if span.SpanKind == trace.SpanKindServer && r["span_id"] == span.SpanContext.SpanID().String() && r["trace_id"] == span.SpanContext.TraceID().String() {
					matched = true
				}
			}
			if !matched || r["span_id"] != records[1]["span_id"] {
				t.Fatal("authentication event must use actual RPC server span")
			}
		})
	}
}

func TestAuthenticationInvalidAndCanceledRequests(t *testing.T) {
	for _, tc := range []struct {
		name, level, outcome string
		code                 codes.Code
	}{
		{"nil", "warn", "rejected", codes.InvalidArgument},
		{"canceled", "info", "canceled", codes.Canceled},
		{"expired", "error", "error", codes.DeadlineExceeded},
	} {
		t.Run(tc.name, func(t *testing.T) {
			output, provider, _ := userLogging(t)
			ctx, span := provider.Tracer("test").Start(context.Background(), "request")
			defer span.End()
			switch tc.name {
			case "canceled":
				var cancel context.CancelFunc
				ctx, cancel = context.WithCancel(ctx)
				cancel()
			case "expired":
				var cancel context.CancelFunc
				ctx, cancel = context.WithDeadline(ctx, time.Now().Add(-time.Second))
				defer cancel()
			}
			result, err := (&Server{users: map[string]string{}}).CheckUser(ctx, nil)
			if result != nil || status.Code(err) != tc.code {
				t.Fatalf("result=%v code=%v", result, status.Code(err))
			}
			records := userRecords(t, output)
			if len(records) != 1 || records[0]["event"] != "authentication.failed" || records[0]["level"] != tc.level || records[0]["outcome"] != tc.outcome {
				t.Fatal(records)
			}
		})
	}
}

func TestUserLoadFailureLogging(t *testing.T) {
	output, _, exporter := userLogging(t)
	client, err := mongo.Connect(context.Background(), options.Client().ApplyURI("mongodb://127.0.0.1:1").SetServerSelectionTimeout(25*time.Millisecond))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := client.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	result, err := loadUsers(context.Background(), client.Database("private-db").Collection("private-users"))
	if err == nil || result != nil {
		t.Fatal("failed load must not publish credentials")
	}
	records := userRecords(t, output)
	if len(records) != 1 || records[0]["event"] != "dependency.failed" || records[0]["dependency.name"] != "mongodb-user" || records[0]["error.type"] != "timeout" {
		t.Fatal(records)
	}
	spans := exporter.GetSpans()
	if len(spans) != 1 || spans[0].SpanKind != trace.SpanKindClient || records[0]["span_id"] != spans[0].SpanContext.SpanID().String() {
		t.Fatal("load failure must use MongoDB dependency span")
	}
}
