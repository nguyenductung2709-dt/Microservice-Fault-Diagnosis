package search

import (
	"context"
	"errors"
	"fmt"
	"net"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/faultpolicy"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	geo "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/geo/proto"
	rate "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate/proto"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/search/proto"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	"github.com/google/uuid"
	_ "github.com/mbobakov/grpc-consul-resolver"
	"github.com/rs/zerolog"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"
)

const name = "srv-search"

// Server implements the search service.
type Server struct {
	pb.UnimplementedSearchServer

	geoClient  geo.GeoClient
	rateClient rate.RateClient
	uuid       string

	TracerProvider trace.TracerProvider
	Port           int
	IpAddr         string
	ConsulAddr     string
	Registry       *registry.Client
}

// duplicateRates is an experiment hook: an owned, expiring policy adds redundant
// rate lookups per search, like duplicated client retries. Absent by default.
var duplicateRates = faultpolicy.New("/tmp/rca-search-duplicate-rates.json", 20)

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
	pb.RegisterSearchServer(srv, s)

	// init grpc clients
	if err := s.initGeoClient("srv-geo"); err != nil {
		return err
	}
	if err := s.initRateClient("srv-rate"); err != nil {
		return err
	}

	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("listen for search RPCs: %w", err)
	}
	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close search listener")
		}
	}()

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Search service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister search service")
	}
}

func (s *Server) initGeoClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return fmt.Errorf("initialize geo client: %w", err)
	}
	s.geoClient = geo.NewGeoClient(conn)
	return nil
}

func (s *Server) initRateClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return fmt.Errorf("initialize rate client: %w", err)
	}
	s.rateClient = rate.NewRateClient(conn)
	return nil
}

func (s *Server) getGprcConn(name string) (*grpc.ClientConn, error) {
	return dialer.Dial(
		fmt.Sprintf("consul://%s/%s", s.ConsulAddr, name),
		dialer.WithTracerProvider(s.TracerProvider),
		withDependencyLogging(name),
		dialer.WithBalancer(s.Registry.Client),
	)
}

// Nearby returns ids of nearby hotels ordered by ranking algo
func (s *Server) Nearby(ctx context.Context, req *pb.NearbyRequest) (result *pb.SearchResult, err error) {
	started := time.Now()
	nearbyCount := 0
	defer func() {
		logger := observability.Logger(ctx)
		level, event, outcome := zerolog.InfoLevel, "search.completed", "success"
		returned := 0
		plans := 0
		if result != nil {
			returned = distinctHotelCount(result.HotelIds)
			plans = len(result.HotelIds)
		}
		if returned == 0 {
			outcome = "empty"
		}
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "search.failed", "error"
			if status.Code(err) == codes.Canceled {
				level, outcome = zerolog.InfoLevel, "canceled"
			}
			if status.Code(err) == codes.InvalidArgument {
				level, outcome = zerolog.WarnLevel, "rejected"
			}
		}
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "nearby_search").Str("outcome", outcome).
			Int("nearby_hotel_count", nearbyCount).Int("returned_hotel_count", returned).Int("returned_rate_plan_count", plans).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Hotel search outcome")
	}()
	if req == nil {
		return nil, status.Error(codes.InvalidArgument, "search request is required")
	}
	nearby, err := s.geoClient.Nearby(ctx, &geo.Request{
		Lat: req.Lat,
		Lon: req.Lon,
	})
	if err != nil {
		return nil, err
	}

	nearbyCount = distinctHotelCount(nearby.HotelIds)

	// find rates for hotels
	rates, err := s.rateClient.GetRates(ctx, &rate.Request{
		HotelIds: nearby.HotelIds,
		InDate:   req.InDate,
		OutDate:  req.OutDate,
	})
	if err != nil {
		return nil, err
	}
	for extra := int(duplicateRates.Value(time.Now())); extra > 0; extra-- {
		if _, err := s.rateClient.GetRates(ctx, &rate.Request{HotelIds: nearby.HotelIds, InDate: req.InDate, OutDate: req.OutDate}); err != nil {
			return nil, err
		}
	}

	// TODO(hw): add simple ranking algo to order hotel ids:
	// * geo distance
	// * price (best discount?)
	// * reviews

	// build the response
	res := new(pb.SearchResult)
	for _, ratePlan := range rates.RatePlans {
		res.HotelIds = append(res.HotelIds, ratePlan.HotelId)
	}
	return res, nil
}

// Rate can return multiple plans for one hotel; log hotel counts separately
// from the number of plan entries without changing the existing RPC response.
func distinctHotelCount(ids []string) int {
	seen := make(map[string]struct{}, len(ids))
	for _, id := range ids {
		if id != "" {
			seen[id] = struct{}{}
		}
	}
	return len(seen)
}
