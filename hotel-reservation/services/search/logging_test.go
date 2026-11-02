package search

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	geo "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/geo/proto"
	rate "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate/proto"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/search/proto"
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

// These fixtures serve controlled responses over real TCP/gRPC connections.
// They do not stand in for the separate smoke check of the deployed application.
type geoFixture struct{ geo.UnimplementedGeoServer }

func (geoFixture) Nearby(_ context.Context, req *geo.Request) (*geo.Result, error) {
	if req.Lat == 0 {
		return &geo.Result{}, nil
	}
	return &geo.Result{HotelIds: []string{"private-hotel-1", "private-hotel-2"}}, nil
}

type rateFixture struct{ rate.UnimplementedRateServer }

func (rateFixture) GetRates(ctx context.Context, req *rate.Request) (*rate.Result, error) {
	switch req.InDate {
	case "private-delay":
		// Model a rate-side dependency deadline, shorter than the caller budget.
		downstream, cancel := context.WithTimeout(ctx, 25*time.Millisecond)
		defer cancel()
		<-downstream.Done()
		return nil, status.Error(codes.DeadlineExceeded, "private-error")
	case "private-invalid":
		return nil, status.Error(codes.InvalidArgument, "private-error")
	case "private-empty":
		return &rate.Result{}, nil
	}
	result := new(rate.Result)
	for _, id := range req.HotelIds {
		result.RatePlans = append(result.RatePlans, &rate.RatePlan{HotelId: id, Code: "private-rate"})
	}
	if req.InDate == "private-duplicate" {
		result.RatePlans = append(result.RatePlans, &rate.RatePlan{HotelId: req.HotelIds[0], Code: "private-other-rate"})
	}
	return result, nil
}

type capturedLogs struct {
	sync.Mutex
	bytes.Buffer
}

func (b *capturedLogs) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}
func (b *capturedLogs) snapshot() string { b.Lock(); defer b.Unlock(); return b.String() }

func serveTestGRPC(t *testing.T, options []grpc.ServerOption, register func(*grpc.Server)) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(options...)
	register(server)
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
			t.Errorf("serve gRPC: %v", err)
		}
	}()
	t.Cleanup(func() { server.GracefulStop(); <-stopped })
	return listener.Addr().String()
}

func TestSearchLoggingOverGRPC(t *testing.T) {
	for _, tc := range []struct {
		name, failure, date, outcome, dependency, errorType, level string
		lat                                                        float32
		code                                                       codes.Code
		nearby, returned                                           int
	}{
		{name: "healthy", date: "private-date", lat: 1, code: codes.OK, nearby: 2, returned: 2, outcome: "success", level: "info"},
		{name: "duplicate_rate_plans", date: "private-duplicate", lat: 1, code: codes.OK, nearby: 2, returned: 3, outcome: "success", level: "info"},
		{name: "no_nearby_hotels", date: "private-date", code: codes.OK, outcome: "empty", level: "info"},
		{name: "no_rates", date: "private-empty", lat: 1, code: codes.OK, nearby: 2, outcome: "empty", level: "info"},
		{name: "geo_unavailable", failure: "geo", date: "private-date", lat: 1, code: codes.Unavailable, outcome: "error", dependency: "geo", errorType: "unavailable", level: "error"},
		{name: "rate_unavailable", failure: "rate", date: "private-date", lat: 1, code: codes.Unavailable, nearby: 2, outcome: "error", dependency: "rate", errorType: "unavailable", level: "error"},
		{name: "rate_timeout", date: "private-delay", lat: 1, code: codes.DeadlineExceeded, nearby: 2, outcome: "error", dependency: "rate", errorType: "timeout", level: "error"},
		{name: "rate_rejection", date: "private-invalid", lat: 1, code: codes.InvalidArgument, nearby: 2, outcome: "rejected", dependency: "rate", errorType: "invalid_argument", level: "warn"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			output := new(capturedLogs)
			var writer io.Writer = output
			if os.Getenv("SEARCH_LOG_CAPTURE") == "1" {
				writer = io.MultiWriter(output, os.Stdout)
			}
			previous := log.Logger
			log.Logger = observability.NewLogger(writer, resource.NewSchemaless(attribute.String("service.name", "search")))
			t.Cleanup(func() { log.Logger = previous })
			exporter := tracetest.NewInMemoryExporter()
			provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
			t.Cleanup(func() {
				if err := provider.Shutdown(context.Background()); err != nil {
					t.Error(err)
				}
			})
			geoAddr := serveTestGRPC(t, nil, func(server *grpc.Server) { geo.RegisterGeoServer(server, geoFixture{}) })
			rateAddr := serveTestGRPC(t, nil, func(server *grpc.Server) { rate.RegisterRateServer(server, rateFixture{}) })
			if tc.failure != "" {
				closed, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				address := closed.Addr().String()
				if err := closed.Close(); err != nil {
					t.Fatal(err)
				}
				if tc.failure == "geo" {
					geoAddr = address
				} else {
					rateAddr = address
				}
			}
			dial := func(address, dependency string) *grpc.ClientConn {
				conn, err := dialer.Dial(address, dialer.WithTracerProvider(provider), withDependencyLogging(dependency))
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() {
					if err := conn.Close(); err != nil {
						t.Error(err)
					}
				})
				return conn
			}
			s := &Server{geoClient: geo.NewGeoClient(dial(geoAddr, "srv-geo")), rateClient: rate.NewRateClient(dial(rateAddr, "srv-rate"))}
			searchAddr := serveTestGRPC(t, []grpc.ServerOption{observability.GRPCServerOption(provider)}, func(server *grpc.Server) { pb.RegisterSearchServer(server, s) })
			connection, err := dialer.Dial(searchAddr, dialer.WithTracerProvider(provider))
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() {
				if err := connection.Close(); err != nil {
					t.Error(err)
				}
			})
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			result, err := pb.NewSearchClient(connection).Nearby(ctx, &pb.NearbyRequest{Lat: tc.lat, Lon: 42.98765, InDate: tc.date, OutDate: "private-end-date"})
			if status.Code(err) != tc.code {
				t.Fatalf("code=%s want=%s", status.Code(err), tc.code)
			}
			if tc.code == codes.OK && len(result.HotelIds) != tc.returned {
				t.Fatalf("returned=%v", result.HotelIds)
			}
			// End logging on the server can follow delivery of the response to the client.
			deadline := time.Now().Add(3 * time.Second)
			for time.Now().Before(deadline) && !strings.Contains(output.snapshot(), `"event":"rpc.server.completed"`) {
				time.Sleep(time.Millisecond)
			}
			// The completion log is emitted immediately before OTel ends the span.
			for time.Now().Before(deadline) {
				ended := false
				for _, span := range exporter.GetSpans() {
					if span.SpanKind == trace.SpanKindServer {
						ended = true
					}
				}
				if ended {
					break
				}
				time.Sleep(time.Millisecond)
			}
			raw := output.snapshot()
			if strings.Contains(raw, "private-") || strings.Contains(raw, "42.98765") {
				t.Fatal("search criteria, hotel/rate details or raw errors leaked")
			}
			var outcome, dependency map[string]any
			var records []map[string]any
			for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
				var record map[string]any
				if err := json.Unmarshal([]byte(line), &record); err != nil {
					t.Fatal(err)
				}
				records = append(records, record)
				switch record["event"] {
				case "search.completed", "search.failed":
					outcome = record
				case "dependency.failed":
					dependency = record
				}
			}
			uniqueHotels := tc.returned
			if tc.name == "duplicate_rate_plans" {
				uniqueHotels = 2
			}
			if outcome["outcome"] != tc.outcome || outcome["level"] != tc.level || outcome["nearby_hotel_count"] != float64(tc.nearby) || outcome["returned_hotel_count"] != float64(uniqueHotels) || outcome["returned_rate_plan_count"] != float64(tc.returned) {
				t.Fatalf("wrong outcome: %v", outcome)
			}
			wantLogs := 2
			if tc.dependency != "" {
				wantLogs++
				if dependency["dependency.name"] != tc.dependency || dependency["error.type"] != tc.errorType || dependency["level"] != tc.level {
					t.Fatalf("wrong dependency failure: %v", dependency)
				}
			}
			if len(records) != wantLogs {
				t.Fatalf("logs=%d want=%d", len(records), wantLogs)
			}
			for _, record := range records {
				matched := false
				for _, span := range exporter.GetSpans() {
					if record["span_id"] != span.SpanContext.SpanID().String() || record["trace_id"] != span.SpanContext.TraceID().String() {
						continue
					}
					want := trace.SpanKindServer
					if record["event"] == "dependency.failed" {
						want = trace.SpanKindClient
					}
					matched = span.SpanKind == want
				}
				if !matched {
					t.Fatalf("wrong or missing active span for %v", record)
				}
			}
		})
	}
}
