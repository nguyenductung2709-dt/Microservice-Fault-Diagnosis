package attractions

import (
	"bytes"
	"context"
	"encoding/json"
	"math"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/attractions/proto"
	"github.com/hailocab/go-geoindex"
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

type attractionsLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *attractionsLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}

func (b *attractionsLogBuffer) snapshot() string {
	b.Lock()
	defer b.Unlock()
	return b.String()
}

func attractionsLogging(t *testing.T) (*attractionsLogBuffer, *sdktrace.TracerProvider, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(attractionsLogBuffer)
	previous, previousProvider := log.Logger, otel.GetTracerProvider()
	log.Logger = observability.NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "attractions")))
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

func attractionsRecords(t *testing.T, output *attractionsLogBuffer) []map[string]any {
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
		if r["service.name"] != "attractions" || r["trace_id"] == nil || r["span_id"] == nil {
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

type hotelStoreFixture struct {
	location point
	err      error
}

func (s hotelStoreFixture) hotel(context.Context, string) (point, error) { return s.location, s.err }

func testAttractionIndex() *geoindex.ClusteringIndex {
	index := geoindex.NewClusteringIndex()
	index.Add(&geoindex.GeoPoint{Pid: "private-near-1", Plat: 37.78, Plon: -122.41})
	index.Add(&geoindex.GeoPoint{Pid: "private-near-2", Plat: 37.781, Plon: -122.411})
	index.Add(&geoindex.GeoPoint{Pid: "private-far", Plat: 40, Plon: -110})
	return index
}

func TestAttractionsLoggingOverGRPC(t *testing.T) {
	for _, category := range []string{"restaurants", "museums", "cinemas"} {
		for _, scenario := range []string{"success", "empty", "missing_hotel", "invalid_request", "index_unavailable", "database_unavailable", "database_timeout", "database_canceled", "malformed_hotel"} {
			t.Run(category+"/"+scenario, func(t *testing.T) {
				output, provider, exporter := attractionsLogging(t)
				store := hotelStoreFixture{location: point{Pid: "private-hotel", Plat: 37.78, Plon: -122.41}}
				index := testAttractionIndex()
				request := &pb.Request{HotelId: "private-hotel"}
				code, returned := codes.OK, 2
				outcome, level, dependencyError := "success", "info", ""
				hotelFound := true
				switch scenario {
				case "empty":
					index, returned, outcome = geoindex.NewClusteringIndex(), 0, "empty"
				case "missing_hotel":
					store.err = mongo.ErrNoDocuments
					returned, outcome, hotelFound = 0, "empty", false
				case "invalid_request":
					request.HotelId = ""
					code = codes.InvalidArgument
				case "index_unavailable":
					index, code = nil, codes.Unavailable
				case "database_unavailable":
					code, dependencyError = codes.Unavailable, "unavailable"
					store.err = status.Error(code, "private-database-error")
				case "database_timeout":
					code, dependencyError = codes.DeadlineExceeded, "timeout"
					store.err = context.DeadlineExceeded
				case "database_canceled":
					code, dependencyError = codes.Canceled, "canceled"
					store.err = context.Canceled
				case "malformed_hotel":
					store.location.Plat = math.NaN()
					code, dependencyError = codes.Internal, "internal"
				}
				if code != codes.OK {
					returned, hotelFound, level, outcome = 0, false, "error", "error"
					switch code {
					case codes.InvalidArgument:
						level, outcome = "warn", "rejected"
					case codes.Canceled:
						level, outcome = "info", "canceled"
					}
				}
				s := &Server{indexR: index, indexM: index, indexC: index, store: store}
				listener, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				server := grpc.NewServer(observability.GRPCServerOption(provider))
				pb.RegisterAttractionsServer(server, s)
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
				client := pb.NewAttractionsClient(conn)
				var result *pb.Result
				switch category {
				case "restaurants":
					result, err = client.NearbyRest(ctx, request)
				case "museums":
					result, err = client.NearbyMus(ctx, request)
				case "cinemas":
					result, err = client.NearbyCinema(ctx, request)
				}
				if status.Code(err) != code || len(result.GetAttractionIds()) != returned {
					t.Fatalf("code=%v count=%v", status.Code(err), len(result.GetAttractionIds()))
				}
				for _, id := range result.GetAttractionIds() {
					if id != "private-near-1" && id != "private-near-2" {
						t.Fatal("spatial lookup returned a distant or unexpected attraction")
					}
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
				records := attractionsRecords(t, output)
				wantLogs := 2
				if dependencyError != "" {
					wantLogs++
				}
				if len(records) != wantLogs {
					t.Fatalf("expected %d logs: %v", wantLogs, records)
				}
				var summary map[string]any
				for _, r := range records {
					kind := trace.SpanKindServer
					if r["event"] == "dependency.failed" {
						kind = trace.SpanKindClient
						if r["dependency.name"] != "mongodb-attractions" || r["error.type"] != dependencyError || r["attraction.category"] != category {
							t.Fatal(r)
						}
					}
					if strings.HasPrefix(r["event"].(string), "attractions.lookup.") {
						summary = r
					}
					matched := false
					for _, span := range exporter.GetSpans() {
						if span.SpanKind == kind && r["span_id"] == span.SpanContext.SpanID().String() && r["trace_id"] == span.SpanContext.TraceID().String() {
							matched = true
						}
					}
					if !matched {
						t.Fatalf("event must use the actual request/dependency span: %v", r)
					}
				}
				if summary["outcome"] != outcome || summary["level"] != level || summary["returned_attraction_count"] != float64(returned) || summary["hotel_found"] != hotelFound || summary["attraction.category"] != category {
					t.Fatal(summary)
				}
			})
		}
	}
}

func TestAttractionsNilCanceledAndLimitedRequests(t *testing.T) {
	for _, scenario := range []string{"nil", "canceled", "expired", "limit", "missing_database"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, _ := attractionsLogging(t)
			ctx, span := provider.Tracer("test").Start(context.Background(), "request")
			defer span.End()
			index := geoindex.NewClusteringIndex()
			for i := 0; i < 8; i++ {
				index.Add(&geoindex.GeoPoint{Pid: string(rune('a' + i)), Plat: 37.78, Plon: -122.41})
			}
			s := &Server{indexR: index, store: hotelStoreFixture{location: point{Pid: "private-hotel", Plat: 37.78, Plon: -122.41}}}
			request := &pb.Request{HotelId: "private-hotel"}
			wantCode := codes.OK
			switch scenario {
			case "nil":
				request, wantCode = nil, codes.InvalidArgument
			case "canceled":
				var cancel context.CancelFunc
				ctx, cancel = context.WithCancel(ctx)
				cancel()
				wantCode = codes.Canceled
			case "expired":
				var cancel context.CancelFunc
				ctx, cancel = context.WithDeadline(ctx, time.Now().Add(-time.Second))
				defer cancel()
				wantCode = codes.DeadlineExceeded
			case "missing_database":
				s.store, wantCode = nil, codes.Unavailable
			}
			result, err := s.NearbyRest(ctx, request)
			if status.Code(err) != wantCode || (wantCode == codes.OK && len(result.GetAttractionIds()) != maxSearchResults) {
				t.Fatalf("unexpected status/count: %v %v", status.Code(err), len(result.GetAttractionIds()))
			}
			attractionsRecords(t, output)
		})
	}
}

func TestAttractionsIndexFailureLogging(t *testing.T) {
	output, _, exporter := attractionsLogging(t)
	client, err := mongo.Connect(context.Background(), options.Client().ApplyURI("mongodb://127.0.0.1:1").SetServerSelectionTimeout(25*time.Millisecond))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := client.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	index, err := loadAttractionIndex(context.Background(), client.Database("private-db").Collection("private-restaurants"), "restaurants")
	if err == nil || index != nil {
		t.Fatal("failed index load must not publish partial index")
	}
	records := attractionsRecords(t, output)
	if len(records) != 1 || records[0]["event"] != "dependency.failed" || records[0]["error.type"] != "timeout" || records[0]["attraction.category"] != "restaurants" {
		t.Fatal(records)
	}
	spans := exporter.GetSpans()
	if len(spans) != 1 || spans[0].SpanKind != trace.SpanKindClient || records[0]["span_id"] != spans[0].SpanContext.SpanID().String() {
		t.Fatal("index load failure must correlate with its MongoDB dependency span")
	}
}
