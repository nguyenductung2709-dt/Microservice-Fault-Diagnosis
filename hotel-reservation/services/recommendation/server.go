package recommendation

import (
	"context"
	"errors"
	"fmt"
	"math"
	"net"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/recommendation/proto"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	"github.com/google/uuid"
	"github.com/hailocab/go-geoindex"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"
)

const name = "srv-recommendation"

// Server implements the recommendation service
type Server struct {
	pb.UnimplementedRecommendationServer

	hotels map[string]Hotel
	uuid   string

	TracerProvider trace.TracerProvider
	Port           int
	IpAddr         string
	MongoClient    *mongo.Client
	Registry       *registry.Client
}

// Run starts the server
func (s *Server) Run(ctx context.Context) error {
	if s.Port == 0 {
		return fmt.Errorf("server port must be set")
	}

	if s.hotels == nil {
		if s.MongoClient == nil {
			return fmt.Errorf("recommendation database is not initialized")
		}
		hotels, err := loadRecommendations(ctx, s.MongoClient.Database("recommendation-db").Collection("recommendation"))
		if err != nil {
			return fmt.Errorf("load recommendation data: %w", err)
		}
		s.hotels = hotels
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

	pb.RegisterRecommendationServer(srv, s)

	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("listen for recommendation RPCs: %w", err)
	}

	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close recommendation listener")
		}
	}()

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Recommendation service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister recommendation service")
	}
}

// GetRecommendations returns recommendations within a given requirement.
func (s *Server) GetRecommendations(ctx context.Context, req *pb.Request) (result *pb.Result, err error) {
	started := time.Now()
	criterion := "invalid"
	defer func() {
		level, event, outcome := zerolog.InfoLevel, "recommendation.lookup.completed", "success"
		returned := 0
		if result != nil {
			returned = len(result.HotelIds)
		}
		if returned == 0 {
			outcome = "empty"
		}
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "recommendation.lookup.failed", "error"
			switch status.Code(err) {
			case codes.InvalidArgument:
				level, outcome = zerolog.WarnLevel, "rejected"
			case codes.Canceled:
				level, outcome = zerolog.InfoLevel, "canceled"
			}
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "get_recommendations").Str("outcome", outcome).
			Str("recommendation.criterion", criterion).Int("candidate_hotel_count", len(s.hotels)).Int("returned_hotel_count", returned).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Recommendation lookup outcome")
	}()
	if err := ctx.Err(); err != nil {
		return nil, status.FromContextError(err).Err()
	}
	if req == nil {
		return nil, status.Error(codes.InvalidArgument, "recommendation request is required")
	}
	switch req.Require {
	case "dis":
		criterion = "distance"
	case "rate":
		criterion = "rating"
	case "price":
		criterion = "price"
	default:
		return nil, status.Error(codes.InvalidArgument, "supported recommendation criterion is required")
	}
	if req.Require == "dis" && !validCoordinates(req.Lat, req.Lon) {
		return nil, status.Error(codes.InvalidArgument, "valid latitude and longitude are required")
	}
	if s.hotels == nil {
		return nil, status.Error(codes.Unavailable, "recommendation data is not initialized")
	}
	res := &pb.Result{HotelIds: []string{}}
	require := req.Require
	switch require {
	case "dis":
		p1 := &geoindex.GeoPoint{
			Pid:  "",
			Plat: req.Lat,
			Plon: req.Lon,
		}
		min := math.MaxFloat64
		for _, hotel := range s.hotels {
			tmp := float64(geoindex.Distance(p1, &geoindex.GeoPoint{
				Pid:  "",
				Plat: hotel.HLat,
				Plon: hotel.HLon,
			})) / 1000
			if tmp < min {
				min = tmp
			}
		}
		for _, hotel := range s.hotels {
			tmp := float64(geoindex.Distance(p1, &geoindex.GeoPoint{
				Pid:  "",
				Plat: hotel.HLat,
				Plon: hotel.HLon,
			})) / 1000
			if tmp == min {
				res.HotelIds = append(res.HotelIds, hotel.HId)
			}
		}
	case "rate":
		max := 0.0
		for _, hotel := range s.hotels {
			if hotel.HRate > max {
				max = hotel.HRate
			}
		}
		for _, hotel := range s.hotels {
			if hotel.HRate == max {
				res.HotelIds = append(res.HotelIds, hotel.HId)
			}
		}
	case "price":
		min := math.MaxFloat64
		for _, hotel := range s.hotels {
			if hotel.HPrice < min {
				min = hotel.HPrice
			}
		}
		for _, hotel := range s.hotels {
			if hotel.HPrice == min {
				res.HotelIds = append(res.HotelIds, hotel.HId)
			}
		}
	}

	return res, nil
}

// loadRecommendations loads the in-memory dataset once at startup. Failed reads
// or decoding never publish a partially populated map.
func loadRecommendations(ctx context.Context, collection *mongo.Collection) (result map[string]Hotel, err error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ctx, span := observability.StartDependency(ctx, "mongodb_recommendation_load", "mongodb", "mongodb-recommendation")
	started := time.Now()
	defer func() {
		defer span.End()
		observability.RecordError(span, err)
		logger := observability.Logger(ctx)
		if err != nil {
			level := zerolog.ErrorLevel
			if observability.ErrorType(err) == "canceled" {
				level = zerolog.InfoLevel
			}
			logger.WithLevel(level).Str("event", "dependency.failed").Str("operation", "mongodb_recommendation_load").
				Str("dependency.name", "mongodb-recommendation").Str("db.system.name", "mongodb").Str("error.type", observability.ErrorType(err)).
				Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not load recommendation data")
			return
		}
		logger.Info().Str("event", "recommendation.data.loaded").Str("operation", "mongodb_recommendation_load").Str("dependency.name", "mongodb-recommendation").
			Str("outcome", "success").Int("loaded_record_count", len(result)).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Recommendation data loaded")
	}()
	cursor, err := collection.Find(ctx, bson.D{})
	if err != nil {
		return nil, err
	}
	// Cursor.All closes the cursor, including on failure.
	var hotels []Hotel
	if err = cursor.All(ctx, &hotels); err != nil {
		return nil, err
	}
	result = make(map[string]Hotel, len(hotels))
	for _, hotel := range hotels {
		result[hotel.HId] = hotel
	}
	return result, nil
}

func validCoordinates(lat, lon float64) bool {
	return !math.IsNaN(lat) && !math.IsNaN(lon) && !math.IsInf(lat, 0) && !math.IsInf(lon, 0) && lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180
}

type Hotel struct {
	HId    string  `bson:"hotelId"`
	HLat   float64 `bson:"lat"`
	HLon   float64 `bson:"lon"`
	HRate  float64 `bson:"rate"`
	HPrice float64 `bson:"price"`
}
