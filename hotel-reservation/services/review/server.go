package review

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/review/proto"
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

const name = "srv-review"

// Server implements the review service
type Server struct {
	pb.UnimplementedReviewServer

	TracerProvider trace.TracerProvider
	Port           int
	IpAddr         string
	MongoClient    *mongo.Client
	Registry       *registry.Client
	MemcClient     *memcache.Client
	uuid           string
	store          reviewStore
	cache          reviewCache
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

	pb.RegisterReviewServer(srv, s)

	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("listen for review RPCs: %w", err)
	}

	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close review listener")
		}
	}()

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Review service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister review service")
	}
}

type ReviewHelper struct {
	ReviewId    string    `bson:"reviewId"`
	HotelId     string    `bson:"hotelId"`
	Name        string    `bson:"name"`
	Rating      float32   `bson:"rating,truncate"`
	Description string    `bson:"description"`
	Image       *pb.Image `bson:"images"`
}

type ImageHelper struct {
	Url     string `bson:"url"`
	Default bool   `bson:"default"`
}

func (s *Server) GetReviews(ctx context.Context, req *pb.Request) (result *pb.Result, err error) {
	started := time.Now()
	cacheStatus, writeFailed := "not_checked", false
	fallback := false
	defer func() {
		level, event, outcome := zerolog.InfoLevel, "review.lookup.completed", "success"
		returned := 0
		if result != nil {
			returned = len(result.Reviews)
		}
		if returned == 0 {
			outcome = "empty"
		}
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "review.lookup.failed", "error"
			switch status.Code(err) {
			case codes.InvalidArgument:
				level, outcome = zerolog.WarnLevel, "rejected"
			case codes.Canceled:
				level, outcome = zerolog.InfoLevel, "canceled"
			}
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "get_reviews").Str("outcome", outcome).
			Int("returned_review_count", returned).Str("cache.status", cacheStatus).Bool("cache_fallback", fallback).Bool("cache_write_failed", writeFailed).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Review lookup outcome")
	}()
	if err := ctx.Err(); err != nil {
		return nil, status.FromContextError(err).Err()
	}
	if req == nil || req.HotelId == "" {
		return nil, status.Error(codes.InvalidArgument, "hotel identifier is required")
	}
	cache := s.reviewCache()
	cacheStatus = "disabled"
	if cache != nil {
		cacheCtx, finish := reviewDependency(ctx, "memcached_get_review", "memcached", "memcached-review", true)
		item, cacheErr := cache.Get(req.HotelId)
		finish(cacheErr)
		switch {
		case errors.Is(cacheErr, memcache.ErrCacheMiss):
			cacheStatus = "miss"
		case cacheErr != nil:
			cacheStatus, fallback = "error", true
		default:
			var reviews []*pb.ReviewComm
			if item != nil && json.Unmarshal(item.Value, &reviews) == nil && validCachedReviews(reviews) {
				cacheStatus = "hit"
				return &pb.Result{Reviews: reviews}, nil
			}
			cacheStatus, fallback = "invalid", true
			logger := observability.Logger(cacheCtx)
			logger.Warn().Str("event", "cache.entries.invalid").Str("operation", "decode_review_cache").Str("dependency.name", "memcached-review").
				Bool("fallback", true).Msg("Invalid review cache entry; reading MongoDB")
		}
	}
	reviews, loadErr := s.loadReviews(ctx, req.HotelId)
	if loadErr != nil {
		return nil, reviewRPCError(loadErr)
	}
	if cache != nil {
		writeFailed = !writeCachedReviews(ctx, cache, req.HotelId, reviews)
	}
	return &pb.Result{Reviews: reviews}, nil
}

func validCachedReviews(reviews []*pb.ReviewComm) bool {
	if reviews == nil {
		return false
	}
	for _, review := range reviews {
		if review == nil {
			return false
		}
	}
	return true
}
