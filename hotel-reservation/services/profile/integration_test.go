package profile

import (
	"context"
	"errors"
	"net"
	"os"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/profile/proto"
	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Real dependencies, isolated inventory and cache keys; no application service
// is stopped and no application profiles are modified.
func TestProfileLoggingDependenciesIntegration(t *testing.T) {
	addr, cacheAddr := os.Getenv("PROFILE_TEST_MONGO_ADDR"), os.Getenv("PROFILE_TEST_MEMC_ADDR")
	if addr == "" || cacheAddr == "" {
		t.Skip("requires PROFILE_TEST_MONGO_ADDR and PROFILE_TEST_MEMC_ADDR")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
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
	db := client.Database("profile_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	for _, scenario := range []string{"cold_and_warm", "missing", "partial", "cache_connection_refused", "mongo_unreachable", "malformed_document", "null_cache"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, exporter := profileLogging(t)
			id, missingID := "private-test-"+uuid.NewString(), "private-missing-"+uuid.NewString()
			cache := memcache.New(cacheAddr)
			defer func() {
				if err := cache.Delete(id); err != nil && err != memcache.ErrCacheMiss {
					t.Error(err)
				}
			}()
			defer func() {
				if err := cache.Delete(missingID); err != nil && err != memcache.ErrCacheMiss {
					t.Error(err)
				}
			}()
			collection := db.Collection(scenario)
			if scenario != "missing" {
				var address any = bson.M{"city": "private-city", "lat": 37.78, "lon": -122.41}
				if scenario == "malformed_document" {
					address = "private-invalid-address"
				}
				if _, err := collection.InsertOne(ctx, bson.M{"id": id, "name": "private-name", "phoneNumber": "private-phone", "description": "private-description", "address": address}); err != nil {
					t.Fatal(err)
				}
			}
			s := &Server{store: mongoProfileStore{collection}, cache: cache}
			request := &pb.Request{HotelIds: []string{id}, Locale: "private-locale"}
			wantCode, wantProfiles, wantMissing := codes.OK, 1, 0
			if scenario == "missing" {
				wantProfiles, wantMissing = 0, 1
			}
			if scenario == "partial" {
				request.HotelIds = append(request.HotelIds, missingID)
				wantMissing = 1
			}
			if scenario == "null_cache" {
				if err := cache.Set(&memcache.Item{Key: id, Value: []byte("null")}); err != nil {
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
					s.store = mongoProfileStore{broken.Database(db.Name()).Collection(scenario)}
					wantCode, wantProfiles = codes.DeadlineExceeded, 0
				}
			}
			if scenario == "malformed_document" {
				wantCode, wantProfiles = codes.Internal, 0
			}
			rpc := profileTestClient(t, s, provider)
			invoke := func() {
				t.Helper()
				result, err := rpc.GetProfiles(ctx, request)
				if status.Code(err) != wantCode || len(result.GetHotels()) != wantProfiles {
					t.Fatalf("result=%v err=%v", result, err)
				}
				for _, hotel := range result.GetHotels() {
					if hotel == nil || hotel.Id != id || hotel.Address == nil {
						t.Fatal("null or unrelated profile returned")
					}
				}
			}
			invoke()
			if scenario == "cold_and_warm" {
				invoke()
			}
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
			records := profileRecords(t, output)
			var summaries []map[string]any
			failures := 0
			for _, r := range records {
				if r["event"] == "profile.lookup.completed" || r["event"] == "profile.lookup.failed" {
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
			if summaries[0]["missing_profile_count"] != float64(wantMissing) {
				t.Fatal(summaries)
			}
			if scenario == "cold_and_warm" && (summaries[0]["cache_miss_hotel_count"] != float64(1) || summaries[1]["cache_hit_hotel_count"] != float64(1)) {
				t.Fatal(summaries)
			}
			if scenario == "partial" && summaries[0]["outcome"] != "partial" {
				t.Fatal(summaries)
			}
			if scenario == "cache_connection_refused" && (summaries[0]["cache_fallback"] != true || failures != 2) {
				t.Fatal(summaries)
			}
			if (scenario == "mongo_unreachable" || scenario == "malformed_document") && failures != 1 {
				t.Fatalf("dependency failures=%d", failures)
			}
			if (scenario == "missing" || scenario == "partial") && failures != 0 {
				t.Fatal("normal absence logged as dependency failure")
			}
			if scenario == "missing" || scenario == "mongo_unreachable" || scenario == "malformed_document" {
				if _, err := cache.Get(id); !errors.Is(err, memcache.ErrCacheMiss) {
					t.Fatalf("missing/failed profile was cached: %v", err)
				}
			}
		})
	}
}
