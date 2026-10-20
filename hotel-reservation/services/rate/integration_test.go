package rate

import (
	"context"
	"encoding/json"
	"os"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate/proto"
	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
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
	defer client.Disconnect(context.Background())
	cache := memcache.New(cacheAddr)
	s := &Server{MongoClient: client, MemcClient: cache}
	id := "rate-test-" + uuid.NewString()
	defer cache.Delete(id)
	// An unknown hotel must yield no plans, even though the real inventory is populated.
	result, err := s.GetRates(ctx, &pb.Request{HotelIds: []string{id}, InDate: "2030-06-01", OutDate: "2030-06-02"})
	if err != nil || len(result.GetRatePlans()) != 0 {
		t.Fatalf("unknown hotel returned unrelated inventory: result=%v err=%v", result, err)
	}
	// The existing implementation fills the cache asynchronously; wait for that
	// write before replacing only our test key with a mixed-hotel entry.
	for {
		if _, err := cache.Get(id); err == nil {
			break
		}
		if ctx.Err() != nil {
			t.Fatal("cold-cache fill did not complete")
		}
		time.Sleep(time.Millisecond)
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
