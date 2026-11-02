package rate

import (
	"context"
	"errors"
	"fmt"
	"net"
	"sort"
	"sync"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate/proto"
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

const name = "srv-rate"

// Server implements the rate service
type Server struct {
	pb.UnimplementedRateServer

	uuid string

	TracerProvider trace.TracerProvider
	Port           int
	IpAddr         string
	MongoClient    *mongo.Client
	Registry       *registry.Client
	MemcClient     *memcache.Client
	store          rateStore
	cache          rateCache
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

	pb.RegisterRateServer(srv, s)

	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("listen for rate RPCs: %w", err)
	}

	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close rate listener")
		}
	}()
	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Rate service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister rate service")
	}
}

// GetRates gets rates for hotels for specific date range.
func (s *Server) GetRates(ctx context.Context, req *pb.Request) (result *pb.Result, err error) {
	started := time.Now()
	requested, hits, misses, invalid, writeFailures := 0, 0, 0, 0, 0
	fallback := false
	defer func() {
		level, event, outcome := zerolog.InfoLevel, "rate.lookup.completed", "success"
		matched, plans := 0, 0
		if result != nil {
			plans = len(result.RatePlans)
			ids := make(map[string]struct{})
			for _, plan := range result.RatePlans {
				ids[plan.HotelId] = struct{}{}
			}
			matched = len(ids)
		}
		if plans == 0 {
			outcome = "empty"
		}
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "rate.lookup.failed", "error"
			if status.Code(err) == codes.InvalidArgument {
				level, outcome = zerolog.WarnLevel, "rejected"
			}
			if status.Code(err) == codes.Canceled {
				level, outcome = zerolog.InfoLevel, "canceled"
			}
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "get_rates").Str("outcome", outcome).
			Int("requested_hotel_count", requested).Int("matched_hotel_count", matched).Int("returned_rate_plan_count", plans).
			Int("cache_hit_hotel_count", hits).Int("cache_miss_hotel_count", misses).Int("invalid_cache_entry_count", invalid).
			Int("cache_write_failure_count", writeFailures).Bool("cache_fallback", fallback).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Rate lookup outcome")
	}()
	if req == nil {
		return nil, status.Error(codes.InvalidArgument, "rate request is required")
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
	plans := make(RatePlans, 0)
	if len(keys) == 0 {
		return &pb.Result{RatePlans: plans}, nil
	}
	cache := s.rateCache()
	cached, readFailed := readCachedRates(ctx, cache, keys)
	fallback = readFailed
	missing := make([]string, 0, len(keys))
	for _, id := range keys {
		item := cached[id]
		if item != nil {
			rows, valid := decodeCachedRates(id, item.Value)
			if valid {
				hits++
				plans = append(plans, rows...)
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
		logger.Warn().Str("event", "cache.entries.invalid").Str("operation", "decode_rate_cache").Str("dependency.name", "memcached-rate").
			Int("invalid_cache_entry_count", invalid).Bool("fallback", true).Msg("Invalid rate cache entries; reading MongoDB")
	}
	type lookup struct {
		plans       RatePlans
		err         error
		writeFailed bool
	}
	results := make([]lookup, len(missing))
	var workers sync.WaitGroup
	for i, id := range missing {
		workers.Add(1)
		go func(i int, id string) {
			defer workers.Done()
			rows, err := s.loadRates(ctx, id)
			results[i] = lookup{plans: rows, err: err}
			if err == nil {
				results[i].writeFailed = !writeCachedRates(ctx, cache, id, rows)
			}
		}(i, id)
	}
	workers.Wait()
	var firstError error
	for _, row := range results {
		if row.writeFailed {
			writeFailures++
			fallback = true
		}
		if row.err != nil {
			if firstError == nil {
				firstError = row.err
			}
			continue
		}
		plans = append(plans, row.plans...)
	}
	if firstError != nil {
		return nil, rateRPCError(firstError)
	}
	sort.Sort(plans)
	return &pb.Result{RatePlans: plans}, nil
}

type RatePlans []*pb.RatePlan

func (r RatePlans) Len() int {
	return len(r)
}

func (r RatePlans) Swap(i, j int) {
	r[i], r[j] = r[j], r[i]
}

func (r RatePlans) Less(i, j int) bool {
	return r[i].RoomType.TotalRate > r[j].RoomType.TotalRate
}
