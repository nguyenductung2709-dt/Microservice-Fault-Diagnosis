package recommendation

import (
	"bytes"
	"context"
	"encoding/json"
	"math"
	"net"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/recommendation/proto"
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

type recommendationLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *recommendationLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}

func (b *recommendationLogBuffer) snapshot() string {
	b.Lock()
	defer b.Unlock()
	return b.String()
}

func recommendationLogging(t *testing.T) (*recommendationLogBuffer, *sdktrace.TracerProvider, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(recommendationLogBuffer)
	previous, previousProvider := log.Logger, otel.GetTracerProvider()
	log.Logger = observability.NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "recommendation")))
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

func recommendationRecords(t *testing.T, output *recommendationLogBuffer) []map[string]any {
	t.Helper()
	raw := output.snapshot()
	if strings.Contains(raw, "private-") || strings.Contains(raw, "91.12345") {
		t.Fatal("request criteria, coordinates, hotel identifiers or raw errors leaked")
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
		if r["service.name"] != "recommendation" || r["trace_id"] == nil || r["span_id"] == nil {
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

func TestRecommendationLoggingOverGRPC(t *testing.T) {
	for _, scenario := range []string{"distance", "rating", "price", "empty_distance", "empty_rating", "empty_price", "invalid_criterion", "invalid_coordinates", "nan", "infinity", "data_unavailable"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, exporter := recommendationLogging(t)
			s := &Server{hotels: map[string]Hotel{
				"private-a": {HId: "private-a", HLat: 0, HLon: 0, HRate: 4, HPrice: 100},
				"private-b": {HId: "private-b", HLat: 0, HLon: 0, HRate: 5, HPrice: 80},
				"private-c": {HId: "private-c", HLat: 1, HLon: 1, HRate: 5, HPrice: 80},
			}}
			request := &pb.Request{Require: "dis", Lat: 0, Lon: 0}
			criterion, outcome, level := "distance", "success", "info"
			code := codes.OK
			wantIDs := []string{"private-a", "private-b"}
			switch scenario {
			case "rating", "empty_rating":
				request.Require, criterion = "rate", "rating"
				wantIDs = []string{"private-b", "private-c"}
			case "price", "empty_price":
				request.Require, criterion = "price", "price"
				wantIDs = []string{"private-b", "private-c"}
			case "invalid_criterion":
				request.Require, criterion = "private-invalid", "invalid"
				code = codes.InvalidArgument
			case "invalid_coordinates":
				request.Lat = 91.12345
				code = codes.InvalidArgument
			case "nan":
				request.Lat, code = math.NaN(), codes.InvalidArgument
			case "infinity":
				request.Lon, code = math.Inf(1), codes.InvalidArgument
			case "data_unavailable":
				s.hotels, code = nil, codes.Unavailable
			}
			if strings.HasPrefix(scenario, "empty_") {
				s.hotels, wantIDs, outcome = map[string]Hotel{}, nil, "empty"
			}
			if code != codes.OK {
				wantIDs, level, outcome = nil, "error", "error"
				if code == codes.InvalidArgument {
					level, outcome = "warn", "rejected"
				}
			}
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			server := grpc.NewServer(observability.GRPCServerOption(provider))
			pb.RegisterRecommendationServer(server, s)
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
			result, err := pb.NewRecommendationClient(conn).GetRecommendations(ctx, request)
			ids := result.GetHotelIds()
			slices.Sort(ids)
			if status.Code(err) != code || !slices.Equal(ids, wantIDs) {
				t.Fatalf("code=%v IDs=%v; want code=%v IDs=%v", status.Code(err), ids, code, wantIDs)
			}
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
			records := recommendationRecords(t, output)
			if len(records) != 2 {
				t.Fatalf("expected lookup and RPC completion logs: %v", records)
			}
			r := records[0]
			event := "recommendation.lookup.completed"
			if code != codes.OK {
				event = "recommendation.lookup.failed"
			}
			if r["event"] != event || r["operation"] != "get_recommendations" || r["level"] != level || r["outcome"] != outcome ||
				r["recommendation.criterion"] != criterion || r["candidate_hotel_count"] != float64(len(s.hotels)) || r["returned_hotel_count"] != float64(len(wantIDs)) {
				t.Fatal(r)
			}
			if code != codes.OK && r["error.type"] != observability.ErrorType(err) {
				t.Fatal("missing classified error")
			}
			matched := false
			for _, span := range exporter.GetSpans() {
				if span.SpanKind == trace.SpanKindServer && r["span_id"] == span.SpanContext.SpanID().String() && r["trace_id"] == span.SpanContext.TraceID().String() {
					matched = true
				}
			}
			if !matched || r["span_id"] != records[1]["span_id"] {
				t.Fatal("lookup event must use actual RPC server span")
			}
		})
	}
}

func TestRecommendationNilAndCanceledRequests(t *testing.T) {
	for _, tc := range []struct {
		name, level, outcome string
		code                 codes.Code
	}{
		{"nil", "warn", "rejected", codes.InvalidArgument},
		{"canceled", "info", "canceled", codes.Canceled},
		{"expired", "error", "error", codes.DeadlineExceeded},
	} {
		t.Run(tc.name, func(t *testing.T) {
			output, provider, _ := recommendationLogging(t)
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
			result, err := (&Server{hotels: map[string]Hotel{}}).GetRecommendations(ctx, nil)
			if result != nil || status.Code(err) != tc.code {
				t.Fatalf("result=%v code=%v", result, status.Code(err))
			}
			records := recommendationRecords(t, output)
			if len(records) != 1 || records[0]["event"] != "recommendation.lookup.failed" || records[0]["level"] != tc.level || records[0]["outcome"] != tc.outcome {
				t.Fatal(records)
			}
		})
	}
}

func TestRecommendationLoadFailureLogging(t *testing.T) {
	output, _, exporter := recommendationLogging(t)
	client, err := mongo.Connect(context.Background(), options.Client().ApplyURI("mongodb://127.0.0.1:1").SetServerSelectionTimeout(25*time.Millisecond))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := client.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	result, err := loadRecommendations(context.Background(), client.Database("private-db").Collection("private-hotels"))
	if err == nil || result != nil {
		t.Fatal("failed load must not publish partial recommendations")
	}
	records := recommendationRecords(t, output)
	if len(records) != 1 || records[0]["event"] != "dependency.failed" || records[0]["dependency.name"] != "mongodb-recommendation" || records[0]["error.type"] != "timeout" {
		t.Fatal(records)
	}
	spans := exporter.GetSpans()
	if len(spans) != 1 || spans[0].SpanKind != trace.SpanKindClient || records[0]["span_id"] != spans[0].SpanContext.SpanID().String() {
		t.Fatal("load failure must use MongoDB dependency span")
	}
}
