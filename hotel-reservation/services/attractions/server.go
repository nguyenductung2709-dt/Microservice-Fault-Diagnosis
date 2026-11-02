package attractions

import (
	"context"
	"errors"
	"fmt"
	"math"
	"net"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/attractions/proto"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	"github.com/google/uuid"
	"github.com/hailocab/go-geoindex"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"
)

const (
	name             = "srv-attractions"
	maxSearchRadius  = 10
	maxSearchResults = 5
)

// Server implements the attractions service
type Server struct {
	pb.UnimplementedAttractionsServer

	indexH *geoindex.ClusteringIndex
	indexR *geoindex.ClusteringIndex
	indexM *geoindex.ClusteringIndex
	indexC *geoindex.ClusteringIndex
	uuid   string
	store  hotelStore

	Registry       *registry.Client
	TracerProvider trace.TracerProvider
	Port           int
	IpAddr         string
	MongoClient    *mongo.Client
}

// Run starts the server
func (s *Server) Run(ctx context.Context) error {
	if s.Port == 0 {
		return fmt.Errorf("server port must be set")
	}

	for _, target := range []struct {
		category string
		index    **geoindex.ClusteringIndex
	}{
		{"hotels", &s.indexH}, {"restaurants", &s.indexR}, {"museums", &s.indexM}, {"cinemas", &s.indexC},
	} {
		if *target.index != nil {
			continue
		}
		if s.MongoClient == nil {
			return fmt.Errorf("attractions database is not initialized")
		}
		index, err := loadAttractionIndex(ctx, s.MongoClient.Database("attractions-db").Collection(target.category), target.category)
		if err != nil {
			return fmt.Errorf("load attractions index: %w", err)
		}
		*target.index = index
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

	pb.RegisterAttractionsServer(srv, s)

	// listener
	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("failed to listen: %v", err)
	}

	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close attractions listener")
		}
	}()

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Attractions service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister attractions service")
	}
}

// NearbyRest returns restaurants close to the hotel.
func (s *Server) NearbyRest(ctx context.Context, req *pb.Request) (*pb.Result, error) {
	return s.nearby(ctx, req, "restaurants", "mongo_restaurant", s.indexR)
}

// NearbyMus returns museums close to the hotel.
func (s *Server) NearbyMus(ctx context.Context, req *pb.Request) (*pb.Result, error) {
	return s.nearby(ctx, req, "museums", "mongo_museum", s.indexM)
}

// NearbyCinema returns cinemas close to the hotel.
func (s *Server) NearbyCinema(ctx context.Context, req *pb.Request) (*pb.Result, error) {
	return s.nearby(ctx, req, "cinemas", "mongo_cinema", s.indexC)
}

func (s *Server) nearby(ctx context.Context, req *pb.Request, category, operation string, index *geoindex.ClusteringIndex) (result *pb.Result, err error) {
	started := time.Now()
	hotelFound := false
	defer func() {
		level, event, outcome := zerolog.InfoLevel, "attractions.lookup.completed", "success"
		returned := 0
		if result != nil {
			returned = len(result.AttractionIds)
		}
		if returned == 0 {
			outcome = "empty"
		}
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "attractions.lookup.failed", "error"
			switch status.Code(err) {
			case codes.InvalidArgument:
				level, outcome = zerolog.WarnLevel, "rejected"
			case codes.Canceled:
				level, outcome = zerolog.InfoLevel, "canceled"
			}
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "nearby_lookup").Str("attraction.category", category).
			Str("outcome", outcome).Bool("hotel_found", hotelFound).Int("returned_attraction_count", returned).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Attractions lookup outcome")
	}()
	if err := ctx.Err(); err != nil {
		return nil, status.FromContextError(err).Err()
	}
	if req == nil || req.HotelId == "" {
		return nil, status.Error(codes.InvalidArgument, "hotel identifier is required")
	}
	if index == nil {
		return nil, status.Error(codes.Unavailable, "attractions index is not initialized")
	}
	hotel, loadErr := s.loadHotel(ctx, operation, category, req.HotelId)
	if errors.Is(loadErr, mongo.ErrNoDocuments) {
		return &pb.Result{AttractionIds: []string{}}, nil
	}
	if loadErr != nil {
		return nil, attractionsRPCError(loadErr)
	}
	hotelFound = true
	points := index.KNearest(&geoindex.GeoPoint{Plat: hotel.Plat, Plon: hotel.Plon}, maxSearchResults, geoindex.Km(maxSearchRadius), func(geoindex.Point) bool { return true })
	result = &pb.Result{AttractionIds: make([]string, 0, len(points))}
	for _, point := range points {
		result.AttractionIds = append(result.AttractionIds, point.Id())
	}
	return result, nil
}

func validCoordinates(lat, lon float64) bool {
	return !math.IsNaN(lat) && !math.IsNaN(lon) && !math.IsInf(lat, 0) && !math.IsInf(lon, 0) && lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180
}

type point struct {
	Pid  string  `bson:"hotelId"`
	Plat float64 `bson:"lat"`
	Plon float64 `bson:"lon"`
}

// Implement Point interface
func (p *point) Lat() float64 { return p.Plat }
func (p *point) Lon() float64 { return p.Plon }
func (p *point) Id() string   { return p.Pid }

type Restaurant struct {
	RestaurantId   string  `bson:"restaurantId"`
	RLat           float64 `bson:"lat"`
	RLon           float64 `bson:"lon"`
	RestaurantName string  `bson:"restaurantName"`
	Rating         float32 `bson:"rating"`
	Type           string  `bson:"type"`
}

// Implement Restaurant interface
func (r *Restaurant) Lat() float64 { return r.RLat }
func (r *Restaurant) Lon() float64 { return r.RLon }
func (r *Restaurant) Id() string   { return r.RestaurantId }

type Museum struct {
	MuseumId   string  `bson:"museumId"`
	MLat       float64 `bson:"lat"`
	MLon       float64 `bson:"lon"`
	MuseumName string  `bson:"museumName"`
	Type       string  `bson:"type"`
}

// Implement Museum interface
func (m *Museum) Lat() float64 { return m.MLat }
func (m *Museum) Lon() float64 { return m.MLon }
func (m *Museum) Id() string   { return m.MuseumId }

type Cinema struct {
	CinemaId   string  `bson:"cinemaId"`
	CLat       float64 `bson:"lat"`
	CLon       float64 `bson:"lon"`
	CinemaName string  `bson:"cinemaName"`
	Type       string  `bson:"type"`
}

// Implement Cinema interface
func (c *Cinema) Lat() float64 { return c.CLat }
func (c *Cinema) Lon() float64 { return c.CLon }
func (c *Cinema) Id() string   { return c.CinemaId }
