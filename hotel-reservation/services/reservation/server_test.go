package reservation

import (
	"context"
	"errors"
	"sync"
	"testing"

	"github.com/bradfitz/gomemcache/memcache"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/reservation/proto"
	"go.mongodb.org/mongo-driver/mongo"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type memoryStore struct {
	mu          sync.Mutex
	capacities  map[string]int
	bookings    []reservation
	insertError error
}

func (m *memoryStore) capacity(_ context.Context, id string) (int, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	n, ok := m.capacities[id]
	if !ok {
		return 0, mongo.ErrNoDocuments
	}
	return n, nil
}
func (m *memoryStore) overlapping(_ context.Context, id, in, out string) ([]reservation, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var matches []reservation
	for _, r := range m.bookings {
		if r.HotelId == id && r.InDate < out && r.OutDate > in {
			matches = append(matches, r)
		}
	}
	return matches, nil
}
func (m *memoryStore) insert(_ context.Context, r reservation) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.insertError != nil {
		return m.insertError
	}
	m.bookings = append(m.bookings, r)
	return nil
}

type memoryCache struct {
	mu    sync.Mutex
	items map[string]*memcache.Item
	fail  bool
}

func (m *memoryCache) GetMulti(keys []string) (map[string]*memcache.Item, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return nil, errors.New("cache offline")
	}
	result := map[string]*memcache.Item{}
	for _, key := range keys {
		if item := m.items[key]; item != nil {
			result[key] = item
		}
	}
	// Real Memcached returns nil error even when all requested keys are absent.
	return result, nil
}
func (m *memoryCache) Set(item *memcache.Item) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.fail {
		return errors.New("cache offline")
	}
	m.items[item.Key] = item
	return nil
}
func (m *memoryCache) clear() {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.items = map[string]*memcache.Item{}
}

func inventoryServer(capacity int) (*Server, *memoryStore, *memoryCache) {
	store := &memoryStore{capacities: map[string]int{"1": capacity, "2": capacity}}
	cache := &memoryCache{items: map[string]*memcache.Item{}}
	return &Server{store: store, cache: cache}, store, cache
}
func request(in, out string, rooms int32) *pb.Request {
	return &pb.Request{HotelId: []string{"1"}, CustomerName: "Guest", InDate: in, OutDate: out, RoomNumber: rooms}
}
func assertAvailable(t *testing.T, s *Server, req *pb.Request, want bool) {
	t.Helper()
	result, err := s.CheckAvailability(context.Background(), req)
	if err != nil {
		t.Fatal(err)
	}
	if (len(result.HotelId) > 0) != want {
		t.Fatalf("available=%v want=%v for %+v", result.HotelId, want, req)
	}
}
func book(t *testing.T, s *Server, req *pb.Request, want bool) {
	t.Helper()
	result, err := s.MakeReservation(context.Background(), req)
	if err != nil {
		t.Fatal(err)
	}
	if (len(result.HotelId) > 0) != want {
		t.Fatalf("booking result=%v want success=%v", result.HotelId, want)
	}
}

func TestCapacityOnColdWarmAndPartialCache(t *testing.T) {
	s, store, cache := inventoryServer(2)
	store.bookings = []reservation{{HotelId: "1", InDate: "2030-06-01", OutDate: "2030-06-02", Number: 1}}
	for _, stage := range []string{"cold", "warm", "partial"} {
		t.Run(stage, func(t *testing.T) {
			if stage == "partial" {
				cache.clear()
				if err := cache.Set(&memcache.Item{Key: s.capacityKey("1"), Value: []byte("2")}); err != nil {
					t.Fatal(err)
				}
			}
			assertAvailable(t, s, request("2030-06-01", "2030-06-02", 1), true)
			assertAvailable(t, s, request("2030-06-01", "2030-06-02", 2), false)
		})
	}
}

func TestBookingConsumesEveryNightAndSurvivesCacheLoss(t *testing.T) {
	s, store, cache := inventoryServer(2)
	stay := request("2030-06-01", "2030-06-04", 2)
	book(t, s, stay, true)
	if len(store.bookings) != 1 {
		t.Fatal("whole stay should be written atomically in one document")
	}
	for _, period := range [][2]string{{"2030-06-01", "2030-06-02"}, {"2030-06-02", "2030-06-03"}, {"2030-06-03", "2030-06-04"}} {
		assertAvailable(t, s, request(period[0], period[1], 1), false)
	}
	assertAvailable(t, s, request("2030-05-31", "2030-06-01", 2), true)
	assertAvailable(t, s, request("2030-06-04", "2030-06-05", 2), true)
	cache.clear()
	assertAvailable(t, s, request("2030-06-02", "2030-06-03", 1), false)
	book(t, s, request("2030-06-02", "2030-06-03", 1), false)
	if len(store.bookings) != 1 {
		t.Fatal("sold-out booking was persisted")
	}
}

func TestLegacyNightlyBookingsAndFailedWholeStay(t *testing.T) {
	s, store, _ := inventoryServer(2)
	store.bookings = []reservation{
		{HotelId: "1", InDate: "2030-06-01", OutDate: "2030-06-02", Number: 1},
		{HotelId: "1", InDate: "2030-06-02", OutDate: "2030-06-03", Number: 2},
	}
	book(t, s, request("2030-06-01", "2030-06-03", 1), false)
	assertAvailable(t, s, request("2030-06-01", "2030-06-02", 1), true)
	if len(store.bookings) != 2 {
		t.Fatal("a rejected stay consumed rooms on its first night")
	}
}

func TestFailedInsertDoesNotConsumeAvailability(t *testing.T) {
	s, store, _ := inventoryServer(1)
	assertAvailable(t, s, request("2030-06-01", "2030-06-02", 1), true)
	store.insertError = errors.New("write failed")
	if _, err := s.MakeReservation(context.Background(), request("2030-06-01", "2030-06-02", 1)); status.Code(err) != codes.Internal {
		t.Fatalf("expected storage error, got %v", err)
	}
	assertAvailable(t, s, request("2030-06-01", "2030-06-02", 1), true)
}

func TestCacheOutageCannotLoseBookingCounts(t *testing.T) {
	s, _, cache := inventoryServer(1)
	assertAvailable(t, s, request("2030-06-01", "2030-06-02", 1), true)
	cache.fail = true
	book(t, s, request("2030-06-01", "2030-06-02", 1), true)
	cache.fail = false // Existing cache still says zero booked rooms.
	assertAvailable(t, s, request("2030-06-01", "2030-06-02", 1), false)
	book(t, s, request("2030-06-01", "2030-06-02", 1), false)
}

func TestConcurrentBookingsDoNotOversell(t *testing.T) {
	s, store, _ := inventoryServer(3)
	var wg sync.WaitGroup
	var accepted int
	var mu sync.Mutex
	for i := 0; i < 30; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			result, err := s.MakeReservation(context.Background(), request("2030-06-01", "2030-06-03", 1))
			if err != nil {
				t.Error(err)
				return
			}
			if len(result.HotelId) > 0 {
				mu.Lock()
				accepted++
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if accepted != 3 || len(store.bookings) != 3 {
		t.Fatalf("accepted=%d records=%d; capacity is 3", accepted, len(store.bookings))
	}
	assertAvailable(t, s, request("2030-06-01", "2030-06-03", 1), false)
}

func TestUnknownHotelAndInvalidRequests(t *testing.T) {
	s, _, _ := inventoryServer(2)
	req := request("2030-06-01", "2030-06-02", 1)
	req.HotelId = []string{"unknown"}
	assertAvailable(t, s, req, false)
	for _, req := range []*pb.Request{nil, request("2030-06-01", "2030-06-01", 1), request("2030-02-30", "2030-03-03", 1), request("2030-06-01", "2030-06-02", 0)} {
		if _, err := s.MakeReservation(context.Background(), req); status.Code(err) != codes.InvalidArgument {
			t.Fatalf("expected invalid argument, got %v", err)
		}
	}
}
