package reservation

import (
	"context"
	"fmt"
	"net"
	"strconv"
	"sync"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/reservation/proto"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	"github.com/google/uuid"
	"github.com/rs/zerolog/log"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"
)

const name = "srv-reservation"

// Server implements the user service
type Server struct {
	pb.UnimplementedReservationServer

	uuid string

	TracerProvider trace.TracerProvider
	Port           int
	IpAddr         string
	MongoClient    *mongo.Client
	Registry       *registry.Client
	MemcClient     *memcache.Client

	// The supplied deployment runs one reservation replica. Reads and writes for
	// each hotel share a lock so cache fills cannot race with a booking.
	hotelLocks      sync.Map
	cacheInit       sync.Once
	cacheNamespace  string
	cacheUnreliable sync.Map
	store           reservationStore
	cache           reservationCache
}

// Run starts the server
func (s *Server) Run(ctx context.Context) error {

	if s.Port == 0 {
		return fmt.Errorf("server port must be set")
	}

	s.uuid = uuid.New().String()

	opts := []grpc.ServerOption{
		grpc.KeepaliveParams(keepalive.ServerParameters{
			Timeout: 120 * time.Second,
		}),
		grpc.KeepaliveEnforcementPolicy(keepalive.EnforcementPolicy{
			PermitWithoutStream: true,
		}),
		observability.GRPCServerOption(s.TracerProvider),
	}

	if tlsopt := tls.GetServerOpt(); tlsopt != nil {
		opts = append(opts, tlsopt)
	}

	srv := grpc.NewServer(opts...)

	pb.RegisterReservationServer(srv, s)

	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		log.Fatal().Msgf("failed to listen: %v", err)
	}

	log.Trace().Msgf("In reservation s.IpAddr = %s, port = %d", s.IpAddr, s.Port)

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	log.Info().Msg("Successfully registered in consul")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	s.Registry.Deregister(s.uuid)
}

// MakeReservation checks authoritative counts and saves the whole stay in one
// MongoDB document. A rejected or failed booking never updates cached counts.
func (s *Server) MakeReservation(ctx context.Context, req *pb.Request) (*pb.Result, error) {
	result := &pb.Result{HotelId: []string{}}
	nights, err := stayNights(req)
	if err != nil {
		return nil, err
	}
	if len(req.HotelId) != 1 || req.HotelId[0] == "" || req.CustomerName == "" {
		return nil, status.Error(codes.InvalidArgument, "one hotel and a guest name are required")
	}
	hotelID := req.HotelId[0]
	unlock := s.lockHotel(hotelID)
	defer unlock()
	capacity, counts, err := s.loadInventory(ctx, hotelID, nights, false)
	if err != nil {
		return nil, err
	}
	if !roomsAvailable(capacity, counts, req.RoomNumber) {
		return result, nil
	}
	booking := reservation{HotelId: hotelID, CustomerName: req.CustomerName, InDate: req.InDate, OutDate: req.OutDate, Number: int(req.RoomNumber)}
	if err := s.reservationStore().insert(ctx, booking); err != nil {
		return nil, status.Error(codes.Internal, "could not save reservation")
	}
	for i := range counts {
		counts[i] += int(req.RoomNumber)
	}
	s.cacheInventory(hotelID, nights, capacity, counts)
	result.HotelId = append(result.HotelId, hotelID)
	return result, nil
}

// CheckAvailability requires enough rooms on every night of the requested stay.
func (s *Server) CheckAvailability(ctx context.Context, req *pb.Request) (*pb.Result, error) {
	result := &pb.Result{HotelId: []string{}}
	nights, err := stayNights(req)
	if err != nil {
		return nil, err
	}
	seen := make(map[string]bool)
	for _, hotelID := range req.HotelId {
		if hotelID == "" || seen[hotelID] {
			continue
		}
		seen[hotelID] = true
		unlock := s.lockHotel(hotelID)
		capacity, counts, err := s.loadInventory(ctx, hotelID, nights, true)
		unlock()
		if status.Code(err) == codes.NotFound {
			continue
		}
		if err != nil {
			return nil, err
		}
		if roomsAvailable(capacity, counts, req.RoomNumber) {
			result.HotelId = append(result.HotelId, hotelID)
		}
	}
	return result, nil
}

type stayNight struct{ in, out string }

func stayNights(req *pb.Request) ([]stayNight, error) {
	if req == nil || req.RoomNumber < 1 || req.RoomNumber > 1000 {
		return nil, status.Error(codes.InvalidArgument, "room count must be between 1 and 1000")
	}
	in, inErr := time.Parse("2006-01-02", req.InDate)
	out, outErr := time.Parse("2006-01-02", req.OutDate)
	if inErr != nil || outErr != nil || !out.After(in) || out.Sub(in) > 365*24*time.Hour {
		return nil, status.Error(codes.InvalidArgument, "invalid stay dates (maximum 365 nights)")
	}
	var nights []stayNight
	for day := in; day.Before(out); day = day.AddDate(0, 0, 1) {
		nights = append(nights, stayNight{day.Format("2006-01-02"), day.AddDate(0, 0, 1).Format("2006-01-02")})
	}
	return nights, nil
}

func roomsAvailable(capacity int, counts []int, rooms int32) bool {
	for _, count := range counts {
		if count+int(rooms) > capacity {
			return false
		}
	}
	return true
}

func (s *Server) lockHotel(hotelID string) func() {
	value, _ := s.hotelLocks.LoadOrStore(hotelID, &sync.Mutex{})
	lock := value.(*sync.Mutex)
	lock.Lock()
	return lock.Unlock
}

func (s *Server) capacityKey(hotelID string) string {
	// Each process starts with a fresh namespace: old or interrupted cache writes
	// from a previous instance can never override the persisted reservation data.
	s.cacheInit.Do(func() { s.cacheNamespace = "reservation:v2:" + uuid.New().String() })
	return s.cacheNamespace + ":" + hotelID + ":cap"
}

func (s *Server) nightKey(hotelID string, night stayNight) string {
	return s.capacityKey(hotelID) + ":" + night.in + ":" + night.out
}

// loadInventory treats absent GetMulti entries as cache misses even when its
// error is nil. Booking checks bypass the cache and always read MongoDB.
func (s *Server) loadInventory(ctx context.Context, hotelID string, nights []stayNight, useCache bool) (int, []int, error) {
	keys := []string{s.capacityKey(hotelID)}
	for _, night := range nights {
		keys = append(keys, s.nightKey(hotelID, night))
	}
	cached := map[string]*memcache.Item{}
	_, cacheUnreliable := s.cacheUnreliable.Load(hotelID)
	if cache := s.reservationCache(); useCache && cache != nil && !cacheUnreliable {
		_, span := observability.StartDependency(ctx, "memcached_reservation_inventory_get_multi", "memcached", "memcached-reserve")
		items, err := cache.GetMulti(keys)
		observability.RecordError(span, err)
		span.End()
		if err == nil {
			cached = items
		}
	}
	read := func(key string) (int, bool) {
		item := cached[key]
		if item == nil {
			return 0, false
		}
		value, err := strconv.Atoi(string(item.Value))
		return value, err == nil && value >= 0
	}
	capacity, found := read(keys[0])
	if !found {
		var err error
		capacity, err = s.reservationStore().capacity(ctx, hotelID)
		if err == mongo.ErrNoDocuments {
			return 0, nil, status.Error(codes.NotFound, "unknown hotel")
		}
		if err != nil || capacity < 0 {
			return 0, nil, status.Error(codes.Internal, "could not read hotel capacity")
		}
	}
	counts := make([]int, len(nights))
	missing := false
	for i := range nights {
		var found bool
		counts[i], found = read(keys[i+1])
		missing = missing || !found
	}
	if missing {
		bookings, err := s.reservationStore().overlapping(ctx, hotelID, nights[0].in, nights[len(nights)-1].out)
		if err != nil {
			return 0, nil, status.Error(codes.Internal, "could not read reservation counts")
		}
		// Count both existing per-night documents and new whole-stay documents.
		for i, night := range nights {
			counts[i] = 0
			for _, booking := range bookings {
				if booking.InDate < night.out && booking.OutDate > night.in {
					counts[i] += booking.Number
				}
			}
		}
	}
	if useCache {
		s.cacheInventory(hotelID, nights, capacity, counts)
	}
	return capacity, counts, nil
}

func (s *Server) cacheInventory(hotelID string, nights []stayNight, capacity int, counts []int) {
	cache := s.reservationCache()
	_, unreliable := s.cacheUnreliable.Load(hotelID)
	if cache == nil || unreliable {
		return
	}
	items := []*memcache.Item{{Key: s.capacityKey(hotelID), Value: []byte(strconv.Itoa(capacity))}}
	for i, night := range nights {
		items = append(items, &memcache.Item{Key: s.nightKey(hotelID, night), Value: []byte(strconv.Itoa(counts[i]))})
	}
	for _, item := range items {
		if err := cache.Set(item); err != nil {
			s.cacheUnreliable.Store(hotelID, true)
			log.Debug().Err(err).Msg("Reservation cache unavailable; MongoDB remains authoritative")
		}
	}
}

type reservation struct {
	HotelId      string `bson:"hotelId"`
	CustomerName string `bson:"customerName"`
	InDate       string `bson:"inDate"`
	OutDate      string `bson:"outDate"`
	Number       int    `bson:"number"`
}

type number struct {
	HotelId string `bson:"hotelId"`
	Number  int    `bson:"numberOfRoom"`
}
