package reservation

import (
	"context"
	"errors"
	"fmt"
	"net"
	"strconv"
	"sync"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/faultpolicy"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/reservation/proto"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	"github.com/google/uuid"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"
)

const name = "srv-reservation"

// Server implements the reservation service.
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
		return fmt.Errorf("listen for reservation RPCs: %w", err)
	}
	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close reservation listener")
		}
	}()

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Reservation service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister reservation service")
	}
}

// MakeReservation checks authoritative counts and saves the whole stay in one
// MongoDB document. A rejected or failed booking never updates cached counts.
func (s *Server) MakeReservation(ctx context.Context, req *pb.Request) (result *pb.Result, err error) {
	started := time.Now()
	result = &pb.Result{HotelId: []string{}}
	event, reason := "booking.failed", "dependency_failed"
	nightCount := 0
	defer func() {
		level := zerolog.InfoLevel
		if event == "booking.failed" {
			level = zerolog.ErrorLevel
		}
		if err != nil && event == "booking.rejected" {
			level = zerolog.WarnLevel
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "make_reservation").
			Str("reason", reason).Int("night_count", nightCount).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if req != nil {
			entry.Int32("room_count", req.RoomNumber)
			if len(req.HotelId) == 1 {
				entry.Str("hotel.id", req.HotelId[0])
			}
		}
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Reservation booking decision")
	}()
	nights, err := stayNights(req)
	if err != nil {
		event, reason = "booking.rejected", "invalid_request"
		return nil, err
	}
	nightCount = len(nights)
	if len(req.HotelId) != 1 || req.HotelId[0] == "" || req.CustomerName == "" {
		event, reason = "booking.rejected", "invalid_request"
		return nil, status.Error(codes.InvalidArgument, "one hotel and a guest name are required")
	}
	hotelID := req.HotelId[0]
	unlock := s.lockHotel(hotelID)
	defer unlock()
	capacity, counts, err := s.loadInventory(ctx, hotelID, nights, false)
	if err != nil {
		if status.Code(err) == codes.NotFound {
			event, reason = "booking.rejected", "unknown_hotel"
		}
		return nil, err
	}
	if !roomsAvailable(capacity, counts, req.RoomNumber) {
		event, reason = "booking.rejected", "insufficient_availability"
		return result, nil
	}
	booking := reservation{HotelId: hotelID, CustomerName: req.CustomerName, InDate: req.InDate, OutDate: req.OutDate, Number: int(req.RoomNumber)}
	if err := s.reservationStore().insert(ctx, booking); err != nil {
		return nil, status.Error(codes.Internal, "could not save reservation")
	}
	for i := range counts {
		counts[i] += int(req.RoomNumber)
	}
	s.cacheInventory(ctx, hotelID, nights, capacity, counts)
	result.HotelId = append(result.HotelId, hotelID)
	event, reason = "booking.accepted", "reserved"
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
		if hold := slowCriticalSection.Value(time.Now()); hold > 0 {
			time.Sleep(time.Duration(hold * float64(time.Millisecond)))
		}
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

// slowCriticalSection is an experiment hook: an owned, expiring policy holds each
// per-hotel lock for extra milliseconds, so concurrent requests queue. Absent by default.
var slowCriticalSection = faultpolicy.New("/tmp/rca-reservation-lock-hold.json", 200)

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
		_, finish := startDependency(ctx, "memcached_reservation_inventory_get_multi", "memcached", "memcached-reserve", hotelID)
		items, err := cache.GetMulti(keys)
		finish(err)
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
		if errors.Is(err, mongo.ErrNoDocuments) {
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
		s.cacheInventory(ctx, hotelID, nights, capacity, counts)
	}
	return capacity, counts, nil
}

func (s *Server) cacheInventory(ctx context.Context, hotelID string, nights []stayNight, capacity int, counts []int) {
	cache := s.reservationCache()
	_, unreliable := s.cacheUnreliable.Load(hotelID)
	if cache == nil || unreliable {
		return
	}
	_, finish := startDependency(ctx, "memcached_reservation_inventory_set", "memcached", "memcached-reserve", hotelID)
	var writeError error
	defer func() { finish(writeError) }()
	items := []*memcache.Item{{Key: s.capacityKey(hotelID), Value: []byte(strconv.Itoa(capacity))}}
	for i, night := range nights {
		items = append(items, &memcache.Item{Key: s.nightKey(hotelID, night), Value: []byte(strconv.Itoa(counts[i]))})
	}
	for _, item := range items {
		if err := cache.Set(item); err != nil {
			s.cacheUnreliable.Store(hotelID, true)
			if writeError == nil {
				writeError = err
			}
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
