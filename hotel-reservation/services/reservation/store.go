package reservation

import (
	"context"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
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
		return s.store
	}
	return mongoReservationStore{db: s.MongoClient.Database("reservation-db")}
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
	ctx, span := observability.StartDependency(ctx, "mongodb_reservation_capacity", "mongodb", "mongodb-reservation")
	defer func() { observability.RecordError(span, err); span.End() }()
	var capacity number
	err = s.db.Collection("number").FindOne(ctx, bson.M{"hotelId": hotelID}).Decode(&capacity)
	return capacity.Number, err
}

func (s mongoReservationStore) overlapping(ctx context.Context, hotelID, in, out string) (rows []reservation, err error) {
	ctx, span := observability.StartDependency(ctx, "mongodb_reservation_counts", "mongodb", "mongodb-reservation")
	defer func() { observability.RecordError(span, err); span.End() }()
	cursor, err := s.db.Collection("reservation").Find(ctx, bson.M{
		"hotelId": hotelID, "inDate": bson.M{"$lt": out}, "outDate": bson.M{"$gt": in},
	})
	if err != nil {
		return nil, err
	}
	defer cursor.Close(ctx)
	var bookings []reservation
	if err := cursor.All(ctx, &bookings); err != nil {
		return nil, err
	}
	return bookings, nil
}

func (s mongoReservationStore) insert(ctx context.Context, booking reservation) (err error) {
	ctx, span := observability.StartDependency(ctx, "mongodb_reservation_insert", "mongodb", "mongodb-reservation")
	defer func() { observability.RecordError(span, err); span.End() }()
	_, err = s.db.Collection("reservation").InsertOne(ctx, booking)
	return err
}
