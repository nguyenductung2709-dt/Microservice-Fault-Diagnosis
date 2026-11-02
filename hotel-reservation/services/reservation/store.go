package reservation

import (
	"context"
	"errors"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
)

type reservationStore interface {
	capacity(context.Context, string) (int, error)
	overlapping(context.Context, string, string, string) ([]reservation, error)
	insert(context.Context, reservation) error
}

type reservationCache interface {
	GetMulti([]string) (map[string]*memcache.Item, error)
	Set(*memcache.Item) error
}

func (s *Server) reservationStore() reservationStore {
	if s.store != nil {
		return observedReservationStore{s.store}
	}
	return observedReservationStore{mongoReservationStore{db: s.MongoClient.Database("reservation-db")}}
}

// Keep instrumentation at the store boundary so failures are logged once, on
// their dependency span, including when a test supplies a failing store.
type observedReservationStore struct{ reservationStore }

func (s observedReservationStore) capacity(ctx context.Context, hotelID string) (value int, err error) {
	ctx, finish := startDependency(ctx, "mongodb_reservation_capacity", "mongodb", "mongodb-reservation", hotelID)
	defer func() { finish(err) }()
	return s.reservationStore.capacity(ctx, hotelID)
}

func (s observedReservationStore) overlapping(ctx context.Context, hotelID, in, out string) (rows []reservation, err error) {
	ctx, finish := startDependency(ctx, "mongodb_reservation_counts", "mongodb", "mongodb-reservation", hotelID)
	defer func() { finish(err) }()
	return s.reservationStore.overlapping(ctx, hotelID, in, out)
}

func (s observedReservationStore) insert(ctx context.Context, booking reservation) (err error) {
	ctx, finish := startDependency(ctx, "mongodb_reservation_insert", "mongodb", "mongodb-reservation", booking.HotelId)
	defer func() { finish(err) }()
	return s.reservationStore.insert(ctx, booking)
}

func startDependency(ctx context.Context, operation, system, dependency, hotelID string) (context.Context, func(error)) {
	ctx, span := observability.StartDependency(ctx, operation, system, dependency)
	started := time.Now()
	return ctx, func(err error) {
		defer span.End()
		observability.RecordError(span, err)
		if err == nil || errors.Is(err, mongo.ErrNoDocuments) || errors.Is(err, memcache.ErrCacheMiss) {
			return
		}
		level := zerolog.ErrorLevel
		if system == "memcached" {
			level = zerolog.WarnLevel
		}
		if errors.Is(err, context.Canceled) {
			level = zerolog.InfoLevel
		}
		logger := observability.Logger(ctx)
		logger.WithLevel(level).Str("event", "dependency.failed").Str("operation", operation).
			Str("dependency.name", dependency).Str("db.system.name", system).Str("hotel.id", hotelID).
			Str("error.type", observability.ErrorType(err)).Bool("fallback", system == "memcached").
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).
			Msg("Reservation dependency operation failed")
	}
}

func (s *Server) reservationCache() reservationCache {
	if s.cache != nil {
		return s.cache
	}
	if s.MemcClient != nil {
		return s.MemcClient
	}
	return nil
}

type mongoReservationStore struct{ db *mongo.Database }

func (s mongoReservationStore) capacity(ctx context.Context, hotelID string) (value int, err error) {
	var capacity number
	err = s.db.Collection("number").FindOne(ctx, bson.M{"hotelId": hotelID}).Decode(&capacity)
	return capacity.Number, err
}

func (s mongoReservationStore) overlapping(ctx context.Context, hotelID, in, out string) (rows []reservation, err error) {
	cursor, err := s.db.Collection("reservation").Find(ctx, bson.M{
		"hotelId": hotelID, "inDate": bson.M{"$lt": out}, "outDate": bson.M{"$gt": in},
	})
	if err != nil {
		return nil, err
	}
	// Cursor.All closes the cursor, including on failure.
	var bookings []reservation
	if err := cursor.All(ctx, &bookings); err != nil {
		return nil, err
	}
	return bookings, nil
}

func (s mongoReservationStore) insert(ctx context.Context, booking reservation) (err error) {
	_, err = s.db.Collection("reservation").InsertOne(ctx, booking)
	return err
}
