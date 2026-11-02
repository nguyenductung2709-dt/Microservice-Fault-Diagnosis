package geo

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/geo/proto"
	"github.com/hailocab/go-geoindex"
	"github.com/rs/zerolog/log"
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

type geoLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *geoLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}
func (b *geoLogBuffer) snapshot() string { b.Lock(); defer b.Unlock(); return b.String() }

func geoLogging(t *testing.T) (*geoLogBuffer, *sdktrace.TracerProvider, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(geoLogBuffer)
	var writer io.Writer = output
	if os.Getenv("GEO_LOG_CAPTURE") == "1" {
		writer = io.MultiWriter(output, os.Stdout)
	}
	previous, previousProvider := log.Logger, otel.GetTracerProvider()
	log.Logger = observability.NewLogger(writer, resource.NewSchemaless(attribute.String("service.name", "geo")))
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

func geoRecords(t *testing.T, output *geoLogBuffer) []map[string]any {
	t.Helper()
	raw := output.snapshot()
	for _, sensitive := range []string{"private-", "header-secret"} {
		if strings.Contains(raw, sensitive) {
			t.Fatalf("sensitive data logged: %s", sensitive)
		}
	}
	var records []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
		if line == "" {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatal(err)
		}
		for _, key := range []string{"lat", "lon", "latitude", "longitude", "hotel.id", "hotel_ids"} {
			if record[key] != nil {
				t.Fatalf("sensitive field logged: %s", key)
			}
		}
		if record["service.name"] != "geo" || record["trace_id"] == nil || record["span_id"] == nil {
			t.Fatalf("missing identity/correlation: %v", record)
		}
		records = append(records, record)
	}
	return records
}

func TestGeoLookupLoggingOverGRPC(t *testing.T) {
	for _, tc := range []struct {
		name, outcome, level, errorType string
		lat, lon                        float32
		unready                         bool
		code                            codes.Code
		count                           int
	}{
		{name: "nearby", lat: 37.78, lon: -122.41, outcome: "success", level: "info", count: 5},
		{name: "empty", lat: 0, lon: 0, outcome: "empty", level: "info"},
		{name: "invalid_latitude", lat: 91, lon: 0, outcome: "rejected", level: "warn", errorType: "invalid_argument", code: codes.InvalidArgument},
		{name: "invalid_longitude", lat: 0, lon: 181, outcome: "rejected", level: "warn", errorType: "invalid_argument", code: codes.InvalidArgument},
		{name: "nan", lat: float32(math.NaN()), lon: 0, outcome: "rejected", level: "warn", errorType: "invalid_argument", code: codes.InvalidArgument},
		{name: "infinite", lat: 0, lon: float32(math.Inf(1)), outcome: "rejected", level: "warn", errorType: "invalid_argument", code: codes.InvalidArgument},
		{name: "index_unready", lat: 0, lon: 0, unready: true, outcome: "error", level: "error", errorType: "unavailable", code: codes.Unavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			output, provider, exporter := geoLogging(t)
			s := &Server{}
			if !tc.unready {
				s.index = geoindex.NewClusteringIndex()
				for i := 0; i < 8; i++ {
					s.index.Add(&point{Pid: fmt.Sprintf("private-hotel-%d", i), Plat: 37.78 + float64(i)*0.0001, Plon: -122.41})
				}
			}
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			server := grpc.NewServer(observability.GRPCServerOption(provider))
			pb.RegisterGeoServer(server, s)
			stopped := make(chan struct{})
			go func() {
				defer close(stopped)
				if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
					t.Errorf("serve gRPC: %v", err)
				}
			}()
			defer func() { server.GracefulStop(); <-stopped }()
			conn, err := dialer.Dial(listener.Addr().String(), dialer.WithTracerProvider(provider))
			if err != nil {
				t.Fatal(err)
			}
			defer func() {
				if err := conn.Close(); err != nil {
					t.Error(err)
				}
			}()
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			result, err := pb.NewGeoClient(conn).Nearby(ctx, &pb.Request{Lat: tc.lat, Lon: tc.lon})
			if status.Code(err) != tc.code || len(result.GetHotelIds()) != tc.count {
				t.Fatalf("result=%v err=%v", result, err)
			}
			deadline := time.Now().Add(time.Second)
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
			records := geoRecords(t, output)
			if len(records) != 2 {
				t.Fatalf("wanted lookup and RPC completion, got %d", len(records))
			}
			r := records[0]
			if r["outcome"] != tc.outcome || r["level"] != tc.level || r["returned_hotel_count"] != float64(tc.count) || r["search_radius_km"] != float64(10) || r["result_limit"] != float64(5) {
				t.Fatalf("wrong lookup: %v", r)
			}
			if tc.errorType != "" && r["error.type"] != tc.errorType {
				t.Fatal(r)
			}
			for _, record := range records {
				matched := false
				for _, span := range exporter.GetSpans() {
					if span.SpanKind == trace.SpanKindServer && record["span_id"] == span.SpanContext.SpanID().String() && record["trace_id"] == span.SpanContext.TraceID().String() {
						matched = true
					}
				}
				if !matched {
					t.Fatalf("wrong server span: %v", record)
				}
			}
		})
	}
}

func TestNilGeoRequestIsRejected(t *testing.T) {
	output, provider, _ := geoLogging(t)
	ctx, span := provider.Tracer(observability.Scope).Start(context.Background(), "geo request")
	defer span.End()
	if _, err := new(Server).Nearby(ctx, nil); status.Code(err) != codes.InvalidArgument {
		t.Fatal(err)
	}
	if r := geoRecords(t, output); len(r) != 1 || r[0]["outcome"] != "rejected" {
		t.Fatal(r)
	}
}
