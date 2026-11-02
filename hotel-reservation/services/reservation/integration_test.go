package reservation

import (
	"context"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

// The integration test uses its own database and cache namespace. It never
// flushes shared Memcached or changes bookings in the application's database.
func TestMongoInventoryIntegration(t *testing.T) {
	addr := os.Getenv("RESERVATION_TEST_MONGO_ADDR")
	if addr == "" {
		t.Skip("set RESERVATION_TEST_MONGO_ADDR to run against MongoDB")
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
	db := client.Database("reservation_test_" + uuid.New().String())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	_, err = db.Collection("number").InsertMany(ctx, []interface{}{number{HotelId: "1", Number: 2}, number{HotelId: "2", Number: 2}})
	if err != nil {
		t.Fatal(err)
	}
	store := mongoReservationStore{db: db}
	if err := store.insert(ctx, reservation{HotelId: "1", CustomerName: "Legacy guest", InDate: "2030-06-02", OutDate: "2030-06-03", Number: 1}); err != nil {
		t.Fatal(err)
	}
	s := &Server{store: store}
	if cacheAddr := os.Getenv("RESERVATION_TEST_MEMC_ADDR"); cacheAddr != "" {
		s.MemcClient = memcache.New(cacheAddr)
	}
	assertAvailable(t, s, request("2030-06-01", "2030-06-04", 2), false)
	book(t, s, request("2030-06-01", "2030-06-04", 2), false)
	book(t, s, request("2030-06-01", "2030-06-04", 1), true)
	assertAvailable(t, s, request("2030-06-01", "2030-06-02", 1), true)
	assertAvailable(t, s, request("2030-06-02", "2030-06-03", 1), false)
	assertAvailable(t, s, request("2030-06-03", "2030-06-04", 1), true)
	assertAvailable(t, s, request("2030-06-04", "2030-06-05", 2), true)
	// Delete only keys belonging to this test's namespace to force real cache misses.
	if s.MemcClient != nil {
		if err := s.MemcClient.Delete(s.capacityKey("1")); err != nil && err != memcache.ErrCacheMiss {
			t.Fatal(err)
		}
		if err := s.MemcClient.Delete(s.nightKey("1", stayNight{"2030-06-02", "2030-06-03"})); err != nil && err != memcache.ErrCacheMiss {
			t.Fatal(err)
		}
	}
	assertAvailable(t, s, request("2030-06-02", "2030-06-03", 1), false)
	// A fresh process must recover counts from durable booking records.
	fresh := &Server{store: store, MemcClient: s.MemcClient}
	assertAvailable(t, fresh, request("2030-06-02", "2030-06-03", 1), false)
	book(t, fresh, request("2030-06-02", "2030-06-03", 1), false)
	count, err := db.Collection("reservation").CountDocuments(ctx, bson.M{"hotelId": "1"})
	if err != nil || count != 2 {
		t.Fatalf("expected one legacy booking plus one whole-stay booking, count=%d err=%v", count, err)
	}
	// Exercise concurrent requests against real MongoDB with a capacity of two.
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			req := request("2030-06-01", "2030-06-03", 1)
			req.HotelId = []string{"2"}
			if _, err := s.MakeReservation(ctx, req); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	count, err = db.Collection("reservation").CountDocuments(ctx, bson.M{"hotelId": "2"})
	if err != nil || count != 2 {
		t.Fatalf("capacity two was not enforced: count=%d err=%v", count, err)
	}
	t.Log("verified real MongoDB/Memcached, nightly capacity, legacy records, cache loss, restart, and concurrent bookings")
}
