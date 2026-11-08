package profile

import (
	"context"
	"errors"
	"fmt"
	"net"
	"sync"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/profile/proto"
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

const name = "srv-profile"

// Server implements the profile service
type Server struct {
	pb.UnimplementedProfileServer

	uuid string

	TracerProvider  trace.TracerProvider
	Port            int
	IpAddr          string
	MongoClient     *mongo.Client
	Registry        *registry.Client
	MemcClient      *memcache.Client
	CacheTTLSeconds int32
	store           profileStore
	cache           profileCache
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

	pb.RegisterProfileServer(srv, s)

	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("listen for profile RPCs: %w", err)
	}

	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close profile listener")
		}
	}()
	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Profile service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister profile service")
	}
}

// GetProfiles returns hotel profiles for requested IDs
func (s *Server) GetProfiles(ctx context.Context, req *pb.Request) (result *pb.Result, err error) {
	started := time.Now()
	requested, missingProfiles, hits, misses, invalid, writeFailures := 0, 0, 0, 0, 0, 0
	fallback := false
	defer func() {
		level, event, outcome := zerolog.InfoLevel, "profile.lookup.completed", "success"
		returned := 0
		if result != nil {
			returned = len(result.Hotels)
		}
		if returned == 0 {
			outcome = "empty"
		} else if missingProfiles > 0 {
			outcome = "partial"
		}
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "profile.lookup.failed", "error"
			if status.Code(err) == codes.InvalidArgument {
				level, outcome = zerolog.WarnLevel, "rejected"
			}
			if status.Code(err) == codes.Canceled {
				level, outcome = zerolog.InfoLevel, "canceled"
			}
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "get_profiles").Str("outcome", outcome).
			Int("requested_hotel_count", requested).Int("returned_profile_count", returned).Int("missing_profile_count", missingProfiles).
			Int("cache_hit_hotel_count", hits).Int("cache_miss_hotel_count", misses).Int("invalid_cache_entry_count", invalid).
			Int("cache_write_failure_count", writeFailures).Bool("cache_fallback", fallback).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Profile lookup outcome")
	}()
	if req == nil {
		return nil, status.Error(codes.InvalidArgument, "profile request is required")
	}
	keys := make([]string, 0, len(req.HotelIds))
	seen := make(map[string]bool)
	for _, id := range req.HotelIds {
		if id == "" {
			return nil, status.Error(codes.InvalidArgument, "hotel identifiers must not be empty")
		}
		if !seen[id] {
			seen[id] = true
			keys = append(keys, id)
		}
	}
	requested = len(keys)
	if len(keys) == 0 {
		return &pb.Result{Hotels: []*pb.Hotel{}}, nil
	}
	cache := s.profileCache()
	cached, readFailed := readCachedProfiles(ctx, cache, keys)
	fallback = readFailed
	hotels := make(map[string]*pb.Hotel, len(keys))
	missing := make([]string, 0, len(keys))
	for _, id := range keys {
		if item := cached[id]; item != nil {
			hotel, valid := decodeCachedProfile(id, item.Value)
			if valid {
				hits++
				hotels[id] = hotel
				continue
			}
			invalid++
		}
		missing = append(missing, id)
	}
	misses = len(missing)
	if invalid > 0 {
		fallback = true
		logger := observability.Logger(ctx)
		logger.Warn().Str("event", "cache.entries.invalid").Str("operation", "decode_profile_cache").Str("dependency.name", "memcached-profile").
			Int("invalid_cache_entry_count", invalid).Bool("fallback", true).Msg("Invalid profile cache entries; reading MongoDB")
	}
	type lookup struct {
		hotel       *pb.Hotel
		err         error
		writeFailed bool
	}
	results := make([]lookup, len(missing))
	var workers sync.WaitGroup
	for i, id := range missing {
		workers.Add(1)
		go func(i int, id string) {
			defer workers.Done()
			hotel, err := s.loadProfile(ctx, id)
			results[i] = lookup{hotel: hotel, err: err}
			if err == nil {
				results[i].writeFailed = !writeCachedProfile(ctx, cache, id, hotel, s.CacheTTLSeconds)
			}
		}(i, id)
	}
	workers.Wait()
	var firstError error
	for i, row := range results {
		if row.writeFailed {
			writeFailures++
			fallback = true
		}
		if errors.Is(row.err, mongo.ErrNoDocuments) {
			missingProfiles++
			continue
		}
		if row.err != nil {
			if firstError == nil {
				firstError = row.err
			}
			continue
		}
		hotels[missing[i]] = row.hotel
	}
	if firstError != nil {
		return nil, profileRPCError(firstError)
	}
	result = &pb.Result{Hotels: make([]*pb.Hotel, 0, len(hotels))}
	for _, id := range keys {
		if hotel := hotels[id]; hotel != nil {
			result.Hotels = append(result.Hotels, hotel)
		}
	}
	return result, nil
}
