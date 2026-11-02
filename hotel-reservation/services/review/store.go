package review

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/review/proto"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type reviewStore interface {
	reviews(context.Context, string) ([]*pb.ReviewComm, error)
}

type reviewCache interface {
	Get(string) (*memcache.Item, error)
	Set(*memcache.Item) error
}

func (s *Server) reviewCache() reviewCache {
	if s.cache != nil {
		return s.cache
	}
	if s.MemcClient != nil {
		return s.MemcClient
	}
	return nil
}

type mongoReviewStore struct{ collection *mongo.Collection }

func (s mongoReviewStore) reviews(ctx context.Context, hotelID string) ([]*pb.ReviewComm, error) {
	cursor, err := s.collection.Find(ctx, bson.M{"hotelId": hotelID})
	if err != nil {
		return nil, err
	}
	// Cursor.All closes the cursor, including on failure.
	var rows []ReviewHelper
	if err := cursor.All(ctx, &rows); err != nil {
		return nil, err
	}
	reviews := make([]*pb.ReviewComm, 0, len(rows))
	for _, row := range rows {
		reviews = append(reviews, &pb.ReviewComm{ReviewId: row.ReviewId, Name: row.Name, Rating: row.Rating, Description: row.Description, Images: row.Image})
	}
	return reviews, nil
}

func (s *Server) loadReviews(ctx context.Context, hotelID string) (reviews []*pb.ReviewComm, err error) {
	ctx, finish := reviewDependency(ctx, "mongo_review", "mongodb", "mongodb-review", false)
	defer func() { finish(err) }()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	store := s.store
	if store == nil {
		if s.MongoClient == nil {
			return nil, status.Error(codes.Unavailable, "review database is not initialized")
		}
		store = mongoReviewStore{s.MongoClient.Database("review-db").Collection("reviews")}
	}
	reviews, err = store.reviews(ctx, hotelID)
	if err != nil {
		return nil, err
	}
	if reviews == nil {
		reviews = []*pb.ReviewComm{}
	}
	return reviews, nil
}

func reviewDependency(ctx context.Context, operation, system, dependency string, fallback bool) (context.Context, func(error)) {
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
		logger.WithLevel(level).Str("event", "dependency.failed").Str("operation", operation).Str("dependency.name", dependency).
			Str("db.system.name", system).Str("error.type", observability.ErrorType(err)).Bool("fallback", fallback).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Review dependency operation failed")
	}
}

func writeCachedReviews(ctx context.Context, cache reviewCache, hotelID string, reviews []*pb.ReviewComm) bool {
	encoded, err := json.Marshal(reviews)
	if err != nil {
		logger := observability.Logger(ctx)
		logger.Warn().Str("event", "cache.encode.failed").Str("operation", "encode_review_cache").Str("dependency.name", "memcached-review").
			Str("error.type", "internal").Msg("Could not encode review cache entry")
		return false
	}
	_, finish := reviewDependency(ctx, "memcached_set_review", "memcached", "memcached-review", true)
	err = cache.Set(&memcache.Item{Key: hotelID, Value: encoded})
	finish(err)
	return err == nil
}

func reviewRPCError(err error) error {
	code := codes.Internal
	switch observability.ErrorType(err) {
	case "timeout":
		code = codes.DeadlineExceeded
	case "canceled":
		code = codes.Canceled
	case "unavailable":
		code = codes.Unavailable
	}
	return status.Error(code, "could not load hotel reviews")
}
