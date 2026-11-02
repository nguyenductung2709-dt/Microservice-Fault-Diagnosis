package rate

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate/proto"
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

type rateLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *rateLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}
func (b *rateLogBuffer) snapshot() string { b.Lock(); defer b.Unlock(); return b.String() }

func rateLogging(t *testing.T) (*rateLogBuffer, *sdktrace.TracerProvider, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(rateLogBuffer)
	var writer io.Writer = output
	if os.Getenv("RATE_LOG_CAPTURE") == "1" {
		writer = io.MultiWriter(output, os.Stdout)
	}
	previous, previousProvider := log.Logger, otel.GetTracerProvider()
	log.Logger = observability.NewLogger(writer, resource.NewSchemaless(attribute.String("service.name", "rate")))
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

func rateRecords(t *testing.T, output *rateLogBuffer) []map[string]any {
	t.Helper()
	raw := output.snapshot()
	if strings.Contains(raw, "private-") {
		t.Fatal("request, plan or raw error data leaked")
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
		if record["service.name"] != "rate" || record["trace_id"] == nil || record["span_id"] == nil {
			t.Fatalf("missing identity/correlation: %v", record)
		}
		records = append(records, record)
	}
	return records
}

type fixtureRateStore struct {
	rows  RatePlans
	err   error
	calls atomic.Int64
}

func (s *fixtureRateStore) rates(context.Context, string) (RatePlans, error) {
	s.calls.Add(1)
	return s.rows, s.err
}

type fixtureRateCache struct {
	sync.Mutex
	items                 map[string]*memcache.Item
	readError, writeError error
}

func (c *fixtureRateCache) GetMulti(keys []string) (map[string]*memcache.Item, error) {
	c.Lock()
	defer c.Unlock()
	if c.readError != nil {
		return nil, c.readError
	}
	items := map[string]*memcache.Item{}
	for _, key := range keys {
		if item := c.items[key]; item != nil {
			items[key] = item
		}
	}
	return items, nil
}
func (c *fixtureRateCache) Set(item *memcache.Item) error {
	c.Lock()
	defer c.Unlock()
	if c.writeError != nil {
		return c.writeError
	}
	c.items[item.Key] = item
	return nil
}

func rateTestClient(t *testing.T, s *Server, provider trace.TracerProvider) pb.RateClient {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(observability.GRPCServerOption(provider))
	pb.RegisterRateServer(server, s)
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
			t.Errorf("serve gRPC: %v", err)
		}
	}()
	t.Cleanup(func() { server.GracefulStop(); <-stopped })
	conn, err := dialer.Dial(listener.Addr().String(), dialer.WithTracerProvider(provider))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := conn.Close(); err != nil {
			t.Error(err)
		}
	})
	return pb.NewRateClient(conn)
}

func waitRateCompletion(t *testing.T, output *rateLogBuffer, exporter *tracetest.InMemoryExporter) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		for _, span := range exporter.GetSpans() {
			if span.SpanKind == trace.SpanKindServer && strings.Contains(output.snapshot(), `"event":"rpc.server.completed"`) {
				return
			}
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("server completion did not finish")
}

func TestRateLoggingOverGRPC(t *testing.T) {
	for _, scenario := range []string{"cold", "warm", "empty", "cache_read_failure", "cache_write_failure", "cache_miss_sentinel", "malformed_cache", "foreign_cache", "mongo_timeout", "mongo_unavailable", "mongo_decode_error", "invalid_inventory", "duplicate_ids", "empty_request"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, exporter := rateLogging(t)
			id := "private-hotel"
			rows := RatePlans{&pb.RatePlan{HotelId: id, Code: "private-plan", RoomType: &pb.RoomType{TotalRate: 100}}, &pb.RatePlan{HotelId: id, Code: "private-plan-2", RoomType: &pb.RoomType{TotalRate: 200}}}
			store := &fixtureRateStore{rows: rows}
			cache := &fixtureRateCache{items: map[string]*memcache.Item{}}
			wantCode, wantHits, wantMisses, wantPlans, wantInvalid, wantWrites := codes.OK, 0, 1, 2, 0, 0
			wantFallback := false
			request := &pb.Request{HotelIds: []string{id}, InDate: "private-start", OutDate: "private-end"}
			switch scenario {
			case "warm":
				var encoded []byte
				for _, row := range rows {
					raw, _ := json.Marshal(row)
					encoded = append(encoded, raw...)
					encoded = append(encoded, '\n')
				}
				cache.items[id] = &memcache.Item{Key: id, Value: encoded}
				wantHits, wantMisses = 1, 0
			case "empty":
				store.rows = nil
				wantPlans = 0
			case "cache_read_failure":
				cache.readError = &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}
				wantFallback = true
			case "cache_write_failure":
				cache.writeError = &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}
				wantFallback, wantWrites = true, 1
			case "cache_miss_sentinel":
				cache.readError = memcache.ErrCacheMiss
			case "malformed_cache":
				cache.items[id] = &memcache.Item{Key: id, Value: []byte("private-invalid-json")}
				wantFallback, wantInvalid = true, 1
			case "foreign_cache":
				raw, _ := json.Marshal(&pb.RatePlan{HotelId: "private-foreign", RoomType: &pb.RoomType{TotalRate: 900}})
				cache.items[id] = &memcache.Item{Key: id, Value: raw}
				wantFallback, wantInvalid = true, 1
			case "mongo_timeout":
				store.err = context.DeadlineExceeded
				wantCode, wantPlans = codes.DeadlineExceeded, 0
			case "mongo_unavailable":
				store.err = &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}
				wantCode, wantPlans = codes.Unavailable, 0
			case "mongo_decode_error":
				store.err = errors.New("private-error-body")
				wantCode, wantPlans = codes.Internal, 0
			case "invalid_inventory":
				store.rows = RatePlans{&pb.RatePlan{HotelId: id}}
				wantCode, wantPlans = codes.Internal, 0
			case "duplicate_ids":
				request.HotelIds = append(request.HotelIds, id)
			case "empty_request":
				request.HotelIds = nil
				wantMisses, wantPlans = 0, 0
			}
			client := rateTestClient(t, &Server{store: store, cache: cache}, provider)
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			result, err := client.GetRates(ctx, request)
			if status.Code(err) != wantCode || len(result.GetRatePlans()) != wantPlans {
				t.Fatalf("result=%v err=%v", result, err)
			}
			if wantPlans == 2 && result.RatePlans[0].RoomType.TotalRate != 200 {
				t.Fatal("rate order changed")
			}
			waitRateCompletion(t, output, exporter)
			records := rateRecords(t, output)
			var summary map[string]any
			for _, r := range records {
				if r["event"] == "rate.lookup.completed" || r["event"] == "rate.lookup.failed" {
					if summary != nil {
						t.Fatal("duplicate lookup summary")
					}
					summary = r
				}
			}
			for field, want := range map[string]any{"cache_hit_hotel_count": float64(wantHits), "cache_miss_hotel_count": float64(wantMisses), "returned_rate_plan_count": float64(wantPlans), "invalid_cache_entry_count": float64(wantInvalid), "cache_write_failure_count": float64(wantWrites), "cache_fallback": wantFallback} {
				if summary[field] != want {
					t.Errorf("%s=%v want %v", field, summary[field], want)
				}
			}
			if store.calls.Load() != int64(wantMisses) {
				t.Fatalf("database calls=%d want %d", store.calls.Load(), wantMisses)
			}
			failures := 0
			for _, r := range records {
				if r["event"] == "dependency.failed" {
					failures++
					if r["dependency.name"] == "memcached-rate" && (r["level"] != "warn" || r["fallback"] != true || r["error.type"] != "unavailable") {
						t.Fatal(r)
					}
				}
				matched := false
				for _, span := range exporter.GetSpans() {
					if r["span_id"] == span.SpanContext.SpanID().String() && r["trace_id"] == span.SpanContext.TraceID().String() {
						kind := trace.SpanKindServer
						if r["event"] == "dependency.failed" {
							kind = trace.SpanKindClient
						}
						matched = span.SpanKind == kind
					}
				}
				if !matched {
					t.Fatalf("wrong active span: %v", r)
				}
			}
			wantFailures := 0
			if wantCode != codes.OK || scenario == "cache_read_failure" || scenario == "cache_write_failure" {
				wantFailures = 1
			}
			if failures != wantFailures {
				t.Fatalf("dependency failures=%d want %d", failures, wantFailures)
			}
		})
	}
}

func TestInvalidRateRequestsAreRejected(t *testing.T) {
	output, provider, _ := rateLogging(t)
	ctx, span := provider.Tracer(observability.Scope).Start(context.Background(), "rate request")
	defer span.End()
	for _, request := range []*pb.Request{nil, {HotelIds: []string{""}}} {
		if _, err := new(Server).GetRates(ctx, request); status.Code(err) != codes.InvalidArgument {
			t.Fatal(err)
		}
	}
	for _, r := range rateRecords(t, output) {
		if r["event"] != "rate.lookup.failed" || r["outcome"] != "rejected" || r["level"] != "warn" {
			t.Fatal(r)
		}
	}
}
