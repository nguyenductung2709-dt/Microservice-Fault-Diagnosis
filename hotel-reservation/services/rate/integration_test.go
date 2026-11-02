package rate

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate/proto"
	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Read-only MongoDB checks; cache writes use unique keys and are cleaned up.
func TestRatesExcludeUnrequestedHotelsIntegration(t *testing.T) {
	addr, cacheAddr := os.Getenv("RATE_TEST_MONGO_ADDR"), os.Getenv("RATE_TEST_MEMC_ADDR")
	if addr == "" || cacheAddr == "" {
		t.Skip("requires RATE_TEST_MONGO_ADDR and RATE_TEST_MEMC_ADDR")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	client, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+addr))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := client.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	cache := memcache.New(cacheAddr)
	s := &Server{MongoClient: client, MemcClient: cache}
	id := "rate-test-" + uuid.NewString()
	defer func() {
		if err := cache.Delete(id); err != nil && err != memcache.ErrCacheMiss {
			t.Error(err)
		}
	}()
	// An unknown hotel must yield no plans, even though the real inventory is populated.
	result, err := s.GetRates(ctx, &pb.Request{HotelIds: []string{id}, InDate: "2030-06-01", OutDate: "2030-06-02"})
	if err != nil || len(result.GetRatePlans()) != 0 {
		t.Fatalf("unknown hotel returned unrelated inventory: result=%v err=%v", result, err)
	}
	// Cache fills now finish inside the request, including cached empty results.
	if _, err := cache.Get(id); err != nil {
		t.Fatalf("empty result was not cached: %v", err)
	}
	// Simulate the mixed inventory cached by the old implementation, under our own key.
	own := &pb.RatePlan{HotelId: id, Code: "test", RoomType: &pb.RoomType{TotalRate: 100}}
	foreign := &pb.RatePlan{HotelId: "unrequested-hotel", Code: "test", RoomType: &pb.RoomType{TotalRate: 200}}
	first, _ := json.Marshal(own)
	second, _ := json.Marshal(foreign)
	if err := cache.Set(&memcache.Item{Key: id, Value: append(append(first, '\n'), append(second, '\n')...)}); err != nil {
		t.Fatal(err)
	}
	result, err = s.GetRates(ctx, &pb.Request{HotelIds: []string{id}})
	if err != nil || len(result.GetRatePlans()) != 1 || result.RatePlans[0].HotelId != id {
		t.Fatalf("polluted cache returned unrequested hotels: result=%v err=%v", result, err)
	}
	t.Log("verified real MongoDB filtering and recovery from mixed-hotel cache entries without modifying inventory")
}

// Actual dependency errors, with inventory in a unique DB and isolated cache
// keys. This never stops application services or alters their inventory.
func TestRateLoggingDependenciesIntegration(t *testing.T) {
	addr, cacheAddr := os.Getenv("RATE_TEST_MONGO_ADDR"), os.Getenv("RATE_TEST_MEMC_ADDR")
	if addr == "" || cacheAddr == "" {
		t.Skip("requires RATE_TEST_MONGO_ADDR and RATE_TEST_MEMC_ADDR")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	client, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+addr))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := client.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	db := client.Database("rate_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	for _, scenario := range []string{"cold_and_warm", "empty", "cache_connection_refused", "mongo_unreachable", "malformed_document", "corrupted_cache"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, exporter := rateLogging(t)
			id := "private-test-" + uuid.NewString()
			cache := memcache.New(cacheAddr)
			defer func() {
				if err := cache.Delete(id); err != nil && err != memcache.ErrCacheMiss {
					t.Error(err)
				}
			}()
			collection := db.Collection(scenario)
			if scenario != "empty" {
				var room any = bson.M{"totalRate": 150}
				if scenario == "malformed_document" {
					room = "private-invalid-room"
				}
				if _, err := collection.InsertOne(ctx, bson.M{"hotelId": id, "code": "private-plan", "roomType": room}); err != nil {
					t.Fatal(err)
				}
			}
			s := &Server{store: mongoRateStore{collection}, cache: cache}
			wantCode, wantPlans := codes.OK, 1
			if scenario == "empty" {
				wantPlans = 0
			}
			if scenario == "corrupted_cache" {
				if err := cache.Set(&memcache.Item{Key: id, Value: []byte("private-invalid-json")}); err != nil {
					t.Fatal(err)
				}
			}
			if scenario == "cache_connection_refused" || scenario == "mongo_unreachable" {
				closed, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				address := closed.Addr().String()
				if err := closed.Close(); err != nil {
					t.Fatal(err)
				}
				if scenario == "cache_connection_refused" {
					s.cache = memcache.New(address)
				} else {
					broken, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+address).SetServerSelectionTimeout(100*time.Millisecond))
					if err != nil {
						t.Fatal(err)
					}
					defer func() {
						if err := broken.Disconnect(context.Background()); err != nil {
							t.Error(err)
						}
					}()
					s.store = mongoRateStore{broken.Database(db.Name()).Collection(scenario)}
					wantCode, wantPlans = codes.DeadlineExceeded, 0
				}
			}
			if scenario == "malformed_document" {
				wantCode, wantPlans = codes.Internal, 0
			}
			rpc := rateTestClient(t, s, provider)
			invoke := func() {
				t.Helper()
				result, err := rpc.GetRates(ctx, &pb.Request{HotelIds: []string{id}, InDate: "private-start", OutDate: "private-end"})
				if status.Code(err) != wantCode || len(result.GetRatePlans()) != wantPlans {
					t.Fatalf("result=%v err=%v", result, err)
				}
			}
			invoke()
			if scenario == "cold_and_warm" {
				invoke()
			}
			// Wait for all server spans; a client can receive its response before End.
			wantCalls := 1
			if scenario == "cold_and_warm" {
				wantCalls = 2
			}
			deadline := time.Now().Add(2 * time.Second)
			for time.Now().Before(deadline) {
				count := 0
				for _, span := range exporter.GetSpans() {
					if span.SpanKind == trace.SpanKindServer {
						count++
					}
				}
				if count == wantCalls {
					break
				}
				time.Sleep(time.Millisecond)
			}
			records := rateRecords(t, output)
			var summaries []map[string]any
			failures := 0
			for _, r := range records {
				if r["event"] == "rate.lookup.completed" || r["event"] == "rate.lookup.failed" {
					summaries = append(summaries, r)
				}
				if r["event"] == "dependency.failed" {
					failures++
					want := "internal"
					if scenario == "cache_connection_refused" {
						want = "unavailable"
					}
					if scenario == "mongo_unreachable" {
						want = "timeout"
					}
					if r["error.type"] != want {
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
					t.Fatalf("wrong span for %v", r)
				}
			}
			if len(summaries) != wantCalls {
				t.Fatalf("summaries=%d want=%d", len(summaries), wantCalls)
			}
			if scenario == "cold_and_warm" && (summaries[0]["cache_miss_hotel_count"] != float64(1) || summaries[1]["cache_hit_hotel_count"] != float64(1)) {
				t.Fatal(summaries)
			}
			if scenario == "cache_connection_refused" && (summaries[0]["cache_fallback"] != true || failures != 2) {
				t.Fatal(summaries)
			}
			if (scenario == "mongo_unreachable" || scenario == "malformed_document") && failures != 1 {
				t.Fatalf("dependency failure count=%d", failures)
			}
		})
	}
}
