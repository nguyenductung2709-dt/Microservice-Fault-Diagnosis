package frontend

import (
	"bytes"
	"context"
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	user "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/user/proto"
	"github.com/rs/zerolog/log"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type frontendLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *frontendLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}

func (b *frontendLogBuffer) snapshot() string {
	b.Lock()
	defer b.Unlock()
	return b.String()
}

type loggingUserServer struct {
	user.UnimplementedUserServer
	code codes.Code
}

func (s loggingUserServer) CheckUser(context.Context, *user.Request) (*user.Result, error) {
	if s.code != codes.OK {
		return nil, status.Error(s.code, "private-error-with-credentials")
	}
	return &user.Result{Correct: true}, nil
}

// Exercise HTTP -> actual gRPC -> dependency log, including the outbound client
// span. Stub clients alone would bypass the stats handler used in production.
func TestFrontendDependencyLogging(t *testing.T) {
	for _, tc := range []struct {
		name, level, outcome, errorType string
		code                            codes.Code
	}{
		{"success", "", "", "", codes.OK},
		{"unavailable", "error", "error", "unavailable", codes.Unavailable},
		{"timeout", "error", "error", "timeout", codes.DeadlineExceeded},
		{"invalid", "warn", "rejected", "invalid_argument", codes.InvalidArgument},
		{"unauthenticated", "warn", "rejected", "unauthenticated", codes.Unauthenticated},
		{"denied", "warn", "rejected", "permission_denied", codes.PermissionDenied},
		{"canceled", "info", "canceled", "canceled", codes.Canceled},
	} {
		t.Run(tc.name, func(t *testing.T) {
			output := new(frontendLogBuffer)
			previous := log.Logger
			log.Logger = observability.NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "frontend")))
			t.Cleanup(func() { log.Logger = previous })
			exporter := tracetest.NewInMemoryExporter()
			provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
			t.Cleanup(func() {
				if err := provider.Shutdown(context.Background()); err != nil {
					t.Error(err)
				}
			})

			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			server := grpc.NewServer()
			user.RegisterUserServer(server, loggingUserServer{code: tc.code})
			stopped := make(chan struct{})
			go func() {
				defer close(stopped)
				if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
					t.Errorf("serve gRPC: %v", err)
				}
			}()
			t.Cleanup(func() { server.Stop(); <-stopped })
			conn, err := dialer.Dial(listener.Addr().String(), dialer.WithTracerProvider(provider), withDependencyLogging("srv-user"))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				if err := conn.Close(); err != nil {
					t.Error(err)
				}
			})
			s := &Server{userClient: user.NewUserClient(conn)}
			params := url.Values{"username": {"private-username"}, "password": {"private-password"}, "customerName": {"private-guest"}}
			r := formRequest("/user?token=private-token", params)
			ctx, cancel := context.WithTimeout(r.Context(), 3*time.Second)
			defer cancel()
			w := httptest.NewRecorder()
			observability.HTTPHandler(provider, "/user", http.HandlerFunc(s.userHandler)).ServeHTTP(w, r.WithContext(ctx))
			wantStatus := http.StatusBadGateway
			if tc.code == codes.OK {
				wantStatus = http.StatusOK
			}
			if w.Code != wantStatus {
				t.Fatalf("HTTP status=%d want=%d", w.Code, wantStatus)
			}

			raw := output.snapshot()
			if strings.Contains(raw, "private-") {
				t.Fatal("credentials, query parameters, payloads or raw errors leaked into logs")
			}
			var dependency, completion map[string]any
			dependencyCount := 0
			for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
				var record map[string]any
				if err := json.Unmarshal([]byte(line), &record); err != nil {
					t.Fatal(err)
				}
				switch record["event"] {
				case "dependency.failed":
					dependency, dependencyCount = record, dependencyCount+1
				case "http.request.completed":
					completion = record
				}
			}
			if completion["http.response.status_code"] != float64(wantStatus) {
				t.Fatalf("missing HTTP completion: %v", completion)
			}
			if tc.code == codes.OK {
				if dependencyCount != 0 {
					t.Fatal("successful RPC logged as a dependency failure")
				}
				return
			}
			if dependencyCount != 1 || dependency["dependency.name"] != "user" || dependency["operation"] != user.User_CheckUser_FullMethodName ||
				dependency["error.type"] != tc.errorType || dependency["level"] != tc.level || dependency["outcome"] != tc.outcome ||
				dependency["rpc.grpc.status_code"] != float64(tc.code) || dependency["service.name"] != "frontend" {
				t.Fatalf("wrong failure event: %v", dependency)
			}
			if duration, ok := dependency["duration_ms"].(float64); !ok || duration < 0 {
				t.Fatalf("missing duration: %v", dependency)
			}
			matched := false
			for _, span := range exporter.GetSpans() {
				if span.SpanKind == trace.SpanKindClient && dependency["span_id"] == span.SpanContext.SpanID().String() &&
					dependency["trace_id"] == span.SpanContext.TraceID().String() && dependency["trace_id"] == completion["trace_id"] &&
					span.Parent.SpanID().String() == completion["span_id"] {
					matched = true
				}
			}
			if !matched {
				t.Fatalf("failure log does not match outbound RPC span under HTTP span: %v", dependency)
			}
		})
	}
}
