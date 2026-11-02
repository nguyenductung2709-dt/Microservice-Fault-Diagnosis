package rate

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate/proto"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type rateStore interface {
	rates(context.Context, string) (RatePlans, error)
}
type rateCache interface {
	GetMulti([]string) (map[string]*memcache.Item, error)
	Set(*memcache.Item) error
}

func (s *Server) rateCache() rateCache {
	if s.cache != nil {
		return s.cache
	}
	if s.MemcClient != nil {
		return s.MemcClient
	}
	return nil
}

type mongoRateStore struct{ collection *mongo.Collection }

func (s mongoRateStore) rates(ctx context.Context, id string) (RatePlans, error) {
	cursor, err := s.collection.Find(ctx, bson.M{"hotelId": id})
	if err != nil {
		return nil, err
	}
	// Cursor.All closes the cursor, including on failure.
	var rows RatePlans
	if err := cursor.All(ctx, &rows); err != nil {
		return nil, err
	}
	return rows, nil
}

func (s *Server) loadRates(ctx context.Context, id string) (rows RatePlans, err error) {
	ctx, finish := rateDependency(ctx, "mongo_rate", "mongodb", "mongodb-rate", false)
	defer func() { finish(err) }()
	store := s.store
	if store == nil {
		if s.MongoClient == nil {
			return nil, status.Error(codes.Unavailable, "rate database is not initialized")
		}
		store = mongoRateStore{s.MongoClient.Database("rate-db").Collection("inventory")}
	}
	rows, err = store.rates(ctx, id)
	if err != nil {
		return nil, err
	}
	for _, plan := range rows {
		if plan == nil || plan.RoomType == nil || plan.HotelId != id {
			return nil, errors.New("invalid rate inventory record")
		}
	}
	return rows, nil
}

func rateDependency(ctx context.Context, operation, system, dependency string, fallback bool) (context.Context, func(error)) {
	ctx, span := observability.StartDependency(ctx, operation, system, dependency)
	started := time.Now()
	return ctx, func(err error) {
		defer span.End()
		observability.RecordError(span, err)
		if err == nil || errors.Is(err, memcache.ErrCacheMiss) {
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
		logger.WithLevel(level).Str("event", "dependency.failed").Str("operation", operation).
			Str("dependency.name", dependency).Str("db.system.name", system).Str("error.type", observability.ErrorType(err)).
			Bool("fallback", fallback).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Rate dependency operation failed")
	}
}

func readCachedRates(ctx context.Context, cache rateCache, keys []string) (map[string]*memcache.Item, bool) {
	if cache == nil {
		return nil, false
	}
	_, finish := rateDependency(ctx, "memcached_get_multi_rate", "memcached", "memcached-rate", true)
	items, err := cache.GetMulti(keys)
	finish(err)
	if err != nil {
		return nil, !errors.Is(err, memcache.ErrCacheMiss)
	}
	return items, false
}

func decodeCachedRates(id string, raw []byte) (RatePlans, bool) {
	rows := make(RatePlans, 0)
	for _, line := range strings.Split(string(raw), "\n") {
		if line == "" {
			continue
		}
		plan := new(pb.RatePlan)
		if err := json.Unmarshal([]byte(line), plan); err != nil || plan.RoomType == nil {
			return nil, false
		}
		// Old cache fills included unrelated hotels. Keep valid matching plans;
		// an entry containing only unrelated plans is a miss, not a cached empty result.
		if plan.HotelId == id {
			rows = append(rows, plan)
		}
	}
	return rows, len(rows) > 0 || len(raw) == 0
}

// Cache fills finish in the request scope, so failures cannot escape logging
// or lose their request context after a fire-and-forget goroutine returns.
func writeCachedRates(ctx context.Context, cache rateCache, id string, rows RatePlans) bool {
	if cache == nil {
		return true
	}
	var buffer strings.Builder
	for _, row := range rows {
		encoded, err := json.Marshal(row)
		if err != nil {
			logger := observability.Logger(ctx)
			logger.Warn().Str("event", "cache.encode.failed").Str("operation", "encode_rate_cache").Str("error.type", "internal").Msg("Could not encode rate cache entry")
			return false
		}
		buffer.Write(encoded)
		buffer.WriteByte('\n')
	}
	_, finish := rateDependency(ctx, "memcached_set_rate", "memcached", "memcached-rate", true)
	err := cache.Set(&memcache.Item{Key: id, Value: []byte(buffer.String())})
	finish(err)
	return err == nil
}

func rateRPCError(err error) error {
	code := codes.Internal
	switch observability.ErrorType(err) {
	case "timeout":
		code = codes.DeadlineExceeded
	case "canceled":
		code = codes.Canceled
	case "unavailable":
		code = codes.Unavailable
	}
	return status.Error(code, "could not load hotel rates")
}
