package profile

import (
	"context"
	"testing"

	"github.com/bradfitz/gomemcache/memcache"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/profile/proto"
)

func TestProfileCacheFillUsesConfiguredExpiration(t *testing.T) {
	for _, ttl := range []int32{0, 2, 30} {
		cache := &fixtureProfileCache{items: map[string]*memcache.Item{}}
		hotel := &pb.Hotel{Id: "1", Address: &pb.Address{}}
		server := &Server{
			store: &fixtureProfileStore{hotels: map[string]*pb.Hotel{"1": hotel}},
			cache: cache, CacheTTLSeconds: ttl,
		}
		if _, err := server.GetProfiles(context.Background(), &pb.Request{HotelIds: []string{"1"}}); err != nil {
			t.Fatal(err)
		}
		if got := cache.items["1"].Expiration; got != ttl {
			t.Fatalf("expiration = %d, want %d", got, ttl)
		}
	}
}
