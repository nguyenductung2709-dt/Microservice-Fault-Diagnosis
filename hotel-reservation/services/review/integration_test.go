package review

import (
	"context"
	"os"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/review/proto"
	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// Uses a temporary database and unique cache keys; application reviews are untouched.
func TestReviewStorageLoggingIntegration(t *testing.T) {
	mongoAddr, cacheAddr := os.Getenv("REVIEW_TEST_MONGO_ADDR"), os.Getenv("REVIEW_TEST_MEMC_ADDR")
	if mongoAddr == "" || cacheAddr == "" {
		t.Skip("requires REVIEW_TEST_MONGO_ADDR and REVIEW_TEST_MEMC_ADDR")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	client, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+mongoAddr))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := client.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	db := client.Database("review_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	cache := memcache.New(cacheAddr)
	cache.Timeout = time.Second
	defer func() {
		if err := cache.Close(); err != nil {
			t.Error(err)
		}
	}()
	for _, scenario := range []string{"miss_then_hit", "corrupt", "empty", "malformed_database"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, _ := reviewLogging(t)
			requestCtx, span := provider.Tracer("test").Start(ctx, "request")
			defer span.End()
			key := "private-" + uuid.NewString()
			defer func() {
				if err := cache.Delete(key); err != nil && err != memcache.ErrCacheMiss {
					t.Error(err)
				}
			}()
			collection := db.Collection(scenario)
			if scenario != "empty" {
				// MongoDB doubles require the explicit float32 rating conversion.
				rating := any(float64(4.2))
				if scenario == "malformed_database" {
					rating = "private-invalid-rating"
				}
				_, err := collection.InsertOne(ctx, bson.M{"hotelId": key, "reviewId": "private-review", "name": "private-guest", "description": "private-content", "rating": rating})
				if err != nil {
					t.Fatal(err)
				}
			}
			if scenario == "corrupt" {
				if err := cache.Set(&memcache.Item{Key: key, Value: []byte("private-corrupt-cache")}); err != nil {
					t.Fatal(err)
				}
			}
			s := &Server{store: mongoReviewStore{collection}, MemcClient: cache}
			result, err := s.GetReviews(requestCtx, &pb.Request{HotelId: key})
			if scenario == "malformed_database" {
				if result != nil || status.Code(err) != codes.Internal {
					t.Fatal("malformed database record must fail without caching partial results")
				}
				if _, err := cache.Get(key); err != memcache.ErrCacheMiss {
					t.Fatalf("failed MongoDB load must not be cached: %v", err)
				}
			} else {
				want := 1
				if scenario == "empty" {
					want = 0
				}
				if err != nil || len(result.GetReviews()) != want {
					t.Fatalf("count=%d err=%v", len(result.GetReviews()), err)
				}
				if want == 1 && result.Reviews[0].Rating != float32(4.2) {
					t.Fatal("database rating conversion failed")
				}
				cached, err := s.GetReviews(requestCtx, &pb.Request{HotelId: key})
				if err != nil || len(cached.GetReviews()) != want {
					t.Fatalf("cache round trip failed: %v", err)
				}
			}
			records := reviewRecords(t, output)
			last := records[len(records)-1]
			if scenario == "malformed_database" {
				if last["event"] != "review.lookup.failed" {
					t.Fatal(last)
				}
			} else if last["event"] != "review.lookup.completed" || last["cache.status"] != "hit" {
				t.Fatal(last)
			}
		})
	}
}
