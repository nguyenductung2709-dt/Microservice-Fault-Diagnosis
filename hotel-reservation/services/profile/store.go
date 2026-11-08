package profile

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/profile/proto"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type profileStore interface {
	profile(context.Context, string) (*pb.Hotel, error)
}
type profileCache interface {
	GetMulti([]string) (map[string]*memcache.Item, error)
	Set(*memcache.Item) error
}

func (s *Server) profileCache() profileCache {
	if s.cache != nil {
		return s.cache
	}
	if s.MemcClient != nil {
		return s.MemcClient
	}
	return nil
}

type mongoProfileStore struct{ collection *mongo.Collection }

func (s mongoProfileStore) profile(ctx context.Context, id string) (*pb.Hotel, error) {
	var record profileRecord
	if err := s.collection.FindOne(ctx, bson.M{"id": id}).Decode(&record); err != nil {
		return nil, err
	}
	return record.hotel(), nil
}

// BSON stores doubles, while the public protobuf uses float32 coordinates.
// Permit the expected precision conversion only on these two storage fields.
type profileRecord struct {
	Id          string                `bson:"id"`
	Name        string                `bson:"name"`
	PhoneNumber string                `bson:"phoneNumber"`
	Description string                `bson:"description"`
	Address     *profileAddressRecord `bson:"address"`
	Images      []*pb.Image           `bson:"images"`
}
type profileAddressRecord struct {
	StreetNumber string  `bson:"streetNumber"`
	StreetName   string  `bson:"streetName"`
	City         string  `bson:"city"`
	State        string  `bson:"state"`
	Country      string  `bson:"country"`
	PostalCode   string  `bson:"postalCode"`
	Lat          float32 `bson:"lat,truncate"`
	Lon          float32 `bson:"lon,truncate"`
}

func (r profileRecord) hotel() *pb.Hotel {
	hotel := &pb.Hotel{Id: r.Id, Name: r.Name, PhoneNumber: r.PhoneNumber, Description: r.Description, Images: r.Images}
	if a := r.Address; a != nil {
		hotel.Address = &pb.Address{StreetNumber: a.StreetNumber, StreetName: a.StreetName, City: a.City, State: a.State, Country: a.Country, PostalCode: a.PostalCode, Lat: a.Lat, Lon: a.Lon}
	}
	return hotel
}
func (s *Server) loadProfile(ctx context.Context, id string) (hotel *pb.Hotel, err error) {
	ctx, finish := profileDependency(ctx, "mongo_profile", "mongodb", "mongodb-profile", false)
	defer func() { finish(err) }()
	store := s.store
	if store == nil {
		if s.MongoClient == nil {
			return nil, status.Error(codes.Unavailable, "profile database is not initialized")
		}
		store = mongoProfileStore{s.MongoClient.Database("profile-db").Collection("hotels")}
	}
	hotel, err = store.profile(ctx, id)
	if err != nil {
		return nil, err
	}
	if !validProfile(id, hotel) {
		return nil, errors.New("invalid hotel profile record")
	}
	return hotel, nil
}
func validProfile(id string, hotel *pb.Hotel) bool {
	return hotel != nil && hotel.Id == id && hotel.Address != nil
}

func profileDependency(ctx context.Context, operation, system, dependency string, fallback bool) (context.Context, func(error)) {
	ctx, span := observability.StartDependency(ctx, operation, system, dependency)
	started := time.Now()
	return ctx, func(err error) {
		defer span.End()
		observability.RecordError(span, err)
		if err == nil || errors.Is(err, memcache.ErrCacheMiss) || errors.Is(err, mongo.ErrNoDocuments) {
			return
		}
		level := zerolog.ErrorLevel
		if fallback {
			level = zerolog.WarnLevel
		}
		if observability.ErrorType(err) == "canceled" {
			level = zerolog.InfoLevel
		}
		logger := observability.Logger(ctx)
		logger.WithLevel(level).Str("event", "dependency.failed").Str("operation", operation).Str("dependency.name", dependency).
			Str("db.system.name", system).Str("error.type", observability.ErrorType(err)).Bool("fallback", fallback).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Profile dependency operation failed")
	}
}
func readCachedProfiles(ctx context.Context, cache profileCache, keys []string) (map[string]*memcache.Item, bool) {
	if cache == nil {
		return nil, false
	}
	_, finish := profileDependency(ctx, "memcached_get_profile", "memcached", "memcached-profile", true)
	items, err := cache.GetMulti(keys)
	finish(err)
	if err != nil {
		return nil, !errors.Is(err, memcache.ErrCacheMiss)
	}
	return items, false
}
func decodeCachedProfile(id string, raw []byte) (*pb.Hotel, bool) {
	hotel := new(pb.Hotel)
	if err := json.Unmarshal(raw, hotel); err != nil {
		return nil, false
	}
	return hotel, validProfile(id, hotel)
}

// Missing/failed MongoDB reads never reach this function, preventing cached nulls.
// Fills finish in the request scope so failures retain their trace context.
func writeCachedProfile(ctx context.Context, cache profileCache, id string, hotel *pb.Hotel, ttlSeconds int32) bool {
	if cache == nil {
		return true
	}
	encoded, err := json.Marshal(hotel)
	if err != nil {
		logger := observability.Logger(ctx)
		logger.Warn().Str("event", "cache.encode.failed").Str("operation", "encode_profile_cache").Str("error.type", "internal").Msg("Could not encode profile cache entry")
		return false
	}
	_, finish := profileDependency(ctx, "memcached_set_profile", "memcached", "memcached-profile", true)
	err = cache.Set(&memcache.Item{Key: id, Value: encoded, Expiration: ttlSeconds})
	finish(err)
	return err == nil
}
func profileRPCError(err error) error {
	code := codes.Internal
	switch observability.ErrorType(err) {
	case "timeout":
		code = codes.DeadlineExceeded
	case "canceled":
		code = codes.Canceled
	case "unavailable":
		code = codes.Unavailable
	}
	return status.Error(code, "could not load hotel profiles")
}
