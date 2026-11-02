package review

import (
	"bytes"
	"context"
	"encoding/json"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/review/proto"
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

type reviewLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *reviewLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}
func (b *reviewLogBuffer) snapshot() string { b.Lock(); defer b.Unlock(); return b.String() }

func reviewLogging(t *testing.T) (*reviewLogBuffer, *sdktrace.TracerProvider, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(reviewLogBuffer)
	previous, previousProvider := log.Logger, otel.GetTracerProvider()
	log.Logger = observability.NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "review")))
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

func reviewRecords(t *testing.T, output *reviewLogBuffer) []map[string]any {
	t.Helper()
	raw := output.snapshot()
	if strings.Contains(raw, "private-") {
		t.Fatal("hotel/review identifiers, guest names, content, images or raw errors leaked")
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
		if r["service.name"] != "review" || r["trace_id"] == nil || r["span_id"] == nil {
			t.Fatalf("missing identity/correlation: %v", r)
		}
		if r["event"] == "dependency.failed" || strings.HasPrefix(r["event"].(string), "review.lookup.") {
			if duration, ok := r["duration_ms"].(float64); !ok || duration < 0 {
				t.Fatalf("missing duration: %v", r)
			}
		}
		records = append(records, r)
	}
	return records
}

type reviewStoreFixture struct {
	rows  []*pb.ReviewComm
	err   error
	calls int
}

func (s *reviewStoreFixture) reviews(context.Context, string) ([]*pb.ReviewComm, error) {
	s.calls++
	return s.rows, s.err
}

type reviewCacheFixture struct {
	raw            []byte
	getErr, setErr error
	sets           int
	stored         []byte
}

func (c *reviewCacheFixture) Get(key string) (*memcache.Item, error) {
	if c.getErr != nil {
		return nil, c.getErr
	}
	return &memcache.Item{Key: key, Value: c.raw}, nil
}
func (c *reviewCacheFixture) Set(item *memcache.Item) error {
	c.sets++
	c.stored = item.Value
	return c.setErr
}

func privateReviews() []*pb.ReviewComm {
	return []*pb.ReviewComm{{ReviewId: "private-review", Name: "private-guest", Description: "private-content", Rating: 4.2, Images: &pb.Image{Url: "private-image"}}}
}

func TestReviewLoggingOverGRPC(t *testing.T) {
	for _, scenario := range []string{"hit", "cached_empty", "miss", "empty", "cache_unavailable", "corrupt", "null", "null_entry", "write_failed", "database_unavailable", "database_timeout", "database_canceled", "cache_disabled", "invalid_request"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, exporter := reviewLogging(t)
			encoded, err := json.Marshal(privateReviews())
			if err != nil {
				t.Fatal(err)
			}
			store := &reviewStoreFixture{rows: privateReviews()}
			cache := &reviewCacheFixture{getErr: memcache.ErrCacheMiss}
			s := &Server{store: store, cache: cache}
			request := &pb.Request{HotelId: "private-hotel"}
			cacheStatus, outcome, level := "miss", "success", "info"
			wantCode, wantReturned, wantReads, wantWrites := codes.OK, 1, 1, 1
			fallback, writeFailed := false, false
			dependency, errorType, dependencyLevel := "", "", ""
			switch scenario {
			case "hit", "cached_empty":
				cache.getErr, cache.raw = nil, encoded
				cacheStatus, wantReads, wantWrites = "hit", 0, 0
				if scenario == "cached_empty" {
					cache.raw, outcome, wantReturned = []byte("[]"), "empty", 0
				}
			case "empty":
				store.rows, outcome, wantReturned = nil, "empty", 0
			case "cache_unavailable":
				cache.getErr = status.Error(codes.Unavailable, "private-cache-error")
				cacheStatus, fallback = "error", true
				dependency, errorType, dependencyLevel = "memcached-review", "unavailable", "warn"
			case "corrupt", "null", "null_entry":
				cache.getErr = nil
				cache.raw = []byte("private-invalid-json")
				switch scenario {
				case "null":
					cache.raw = []byte("null")
				case "null_entry":
					cache.raw = []byte("[null]")
				}
				cacheStatus, fallback = "invalid", true
			case "write_failed":
				cache.setErr = status.Error(codes.Unavailable, "private-write-error")
				writeFailed = true
				dependency, errorType, dependencyLevel = "memcached-review", "unavailable", "warn"
			case "database_unavailable", "database_timeout", "database_canceled":
				wantCode, errorType, dependencyLevel = codes.Unavailable, "unavailable", "error"
				switch scenario {
				case "database_timeout":
					wantCode, errorType = codes.DeadlineExceeded, "timeout"
				case "database_canceled":
					wantCode, errorType, dependencyLevel = codes.Canceled, "canceled", "info"
				}
				store.err = status.Error(wantCode, "private-database-error")
				dependency, wantReturned, wantWrites = "mongodb-review", 0, 0
				outcome, level = "error", "error"
				if wantCode == codes.Canceled {
					outcome, level = "canceled", "info"
				}
			case "cache_disabled":
				s.cache, cacheStatus, wantWrites = nil, "disabled", 0
			case "invalid_request":
				request.HotelId = ""
				wantCode, wantReturned, wantReads, wantWrites = codes.InvalidArgument, 0, 0, 0
				cacheStatus, outcome, level = "not_checked", "rejected", "warn"
			}

			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			server := grpc.NewServer(observability.GRPCServerOption(provider))
			pb.RegisterReviewServer(server, s)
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
			result, err := pb.NewReviewClient(conn).GetReviews(ctx, request)
			if status.Code(err) != wantCode || len(result.GetReviews()) != wantReturned {
				t.Fatalf("code=%v result count=%d", status.Code(err), len(result.GetReviews()))
			}
			if wantCode == codes.OK && wantReturned > 0 && (result.Reviews[0].Name != "private-guest" || result.Reviews[0].Description != "private-content") {
				t.Fatal("review contents must be preserved in responses")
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
			if store.calls != wantReads || cache.sets != wantWrites {
				t.Fatalf("database reads=%d cache writes=%d", store.calls, cache.sets)
			}
			if scenario == "empty" && string(cache.stored) != "[]" {
				t.Fatal("empty reviews must be cached as []")
			}
			records := reviewRecords(t, output)
			var summary, failure map[string]any
			invalidEvents := 0
			for _, r := range records {
				switch r["event"] {
				case "review.lookup.completed", "review.lookup.failed":
					summary = r
				case "dependency.failed":
					failure = r
				case "cache.entries.invalid":
					invalidEvents++
				}
				matched := false
				for _, span := range exporter.GetSpans() {
					if r["trace_id"] == span.SpanContext.TraceID().String() && r["span_id"] == span.SpanContext.SpanID().String() {
						kind := trace.SpanKindServer
						if r["event"] == "dependency.failed" || r["event"] == "cache.entries.invalid" {
							kind = trace.SpanKindClient
						}
						matched = span.SpanKind == kind
					}
				}
				if !matched {
					t.Fatalf("event must correlate with its actual request/dependency span: %v", r)
				}
			}
			if summary["cache.status"] != cacheStatus || summary["outcome"] != outcome || summary["level"] != level || summary["returned_review_count"] != float64(wantReturned) || summary["cache_fallback"] != fallback || summary["cache_write_failed"] != writeFailed {
				t.Fatalf("unexpected summary: %v", summary)
			}
			if dependency != "" {
				if failure["dependency.name"] != dependency || failure["error.type"] != errorType || failure["level"] != dependencyLevel {
					t.Fatalf("unexpected dependency failure: %v", failure)
				}
			} else if failure != nil {
				t.Fatalf("normal cache misses/empty results must not be dependency failures: %v", failure)
			}
			if cacheStatus == "invalid" && invalidEvents != 1 {
				t.Fatal("missing cache corruption event")
			}
		})
	}
}

func TestReviewNilAndCanceledRequests(t *testing.T) {
	for _, canceled := range []bool{false, true} {
		t.Run(map[bool]string{false: "nil", true: "canceled"}[canceled], func(t *testing.T) {
			output, provider, _ := reviewLogging(t)
			ctx, span := provider.Tracer("test").Start(context.Background(), "request")
			defer span.End()
			wantCode := codes.InvalidArgument
			if canceled {
				var cancel context.CancelFunc
				ctx, cancel = context.WithCancel(ctx)
				cancel()
				wantCode = codes.Canceled
			}
			result, err := (&Server{}).GetReviews(ctx, nil)
			if result != nil || status.Code(err) != wantCode {
				t.Fatal("invalid/canceled requests must return before accessing dependencies")
			}
			if len(reviewRecords(t, output)) != 1 {
				t.Fatal("expected one outcome event")
			}
		})
	}
}

func TestReviewMissingDatabase(t *testing.T) {
	output, provider, _ := reviewLogging(t)
	ctx, span := provider.Tracer("test").Start(context.Background(), "request")
	defer span.End()
	result, err := (&Server{}).GetReviews(ctx, &pb.Request{HotelId: "private-hotel"})
	if result != nil || status.Code(err) != codes.Unavailable || strings.Contains(err.Error(), "private-") {
		t.Fatal("missing database must return a sanitized unavailable error")
	}
	if len(reviewRecords(t, output)) != 2 {
		t.Fatal("expected dependency failure and lookup outcome")
	}
}
