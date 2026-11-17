package geo

import (
	"context"
	"errors"
	"fmt"
	"math"
	"net"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/faultpolicy"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/geo/proto"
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

const (
	name             = "srv-geo"
	maxSearchRadius  = 10
	maxSearchResults = 5
)

// Server implements the geo service
type Server struct {
	pb.UnimplementedGeoServer

	index *geoindex.ClusteringIndex
	uuid  string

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

	if s.index == nil {
		var err error
		s.index, err = newGeoIndex(ctx, s.MongoClient)
		if err != nil {
			return fmt.Errorf("load geographic index: %w", err)
		}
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

	pb.RegisterGeoServer(srv, s)

	// listener
	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("listen for geo RPCs: %w", err)
	}
	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close geo listener")
		}
	}()

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("Geo service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister geo service")
	}
}

// Nearby returns all hotels within a given distance.
func (s *Server) Nearby(ctx context.Context, req *pb.Request) (result *pb.Result, err error) {
	started := time.Now()
	defer func() {
		level, event, outcome := zerolog.InfoLevel, "geo.lookup.completed", "success"
		count := 0
		if result != nil {
			count = len(result.HotelIds)
		}
		if count == 0 {
			outcome = "empty"
		}
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "geo.lookup.failed", "error"
			if status.Code(err) == codes.InvalidArgument {
				level, outcome = zerolog.WarnLevel, "rejected"
			}
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "nearby_lookup").Str("outcome", outcome).
			Int("returned_hotel_count", count).Int("search_radius_km", maxSearchRadius).Int("result_limit", maxSearchResults).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Geographic lookup outcome")
	}()
	if req == nil || !validCoordinates(float64(req.Lat), float64(req.Lon)) {
		return nil, status.Error(codes.InvalidArgument, "valid latitude and longitude are required")
	}
	if s.index == nil {
		return nil, status.Error(codes.Unavailable, "geographic index is not initialized")
	}
	result = &pb.Result{}
	points := s.getNearbyPoints(float64(req.Lat), float64(req.Lon))
	for _, p := range points {
		result.HotelIds = append(result.HotelIds, p.Id())
	}
	if budget := extraRanking.Value(time.Now()); budget > 0 {
		rerank(float64(req.Lat), float64(req.Lon), points, time.Duration(budget*float64(time.Millisecond)))
	}
	return result, nil
}

// extraRanking is an experiment hook: an owned, expiring policy makes each lookup
// spend extra CPU on redundant distance re-ranking, like an inefficient code path
// shipped in a deploy. The value is milliseconds of computation. Absent by default.
var extraRanking = faultpolicy.New("/tmp/rca-geo-extra-ranking.json", 100)

// rerank repeatedly recomputes great-circle distances to the returned points until
// the budget is spent. It is pure computation: no locks, I/O or sleeping.
func rerank(lat, lon float64, points []geoindex.Point, budget time.Duration) float64 {
	deadline, total := time.Now().Add(budget), 0.0
	for time.Now().Before(deadline) {
		for i := 0; i < 2000; i++ {
			for _, p := range points {
				total += haversineKm(lat, lon, p.Lat(), p.Lon()+float64(i)*1e-9)
			}
			if len(points) == 0 {
				total += haversineKm(lat, lon, lat, lon+float64(i)*1e-9)
			}
		}
	}
	return total
}

func haversineKm(lat1, lon1, lat2, lon2 float64) float64 {
	const radians = math.Pi / 180
	dLat, dLon := (lat2-lat1)*radians, (lon2-lon1)*radians
	a := math.Sin(dLat/2)*math.Sin(dLat/2) + math.Cos(lat1*radians)*math.Cos(lat2*radians)*math.Sin(dLon/2)*math.Sin(dLon/2)
	return 6371 * 2 * math.Atan2(math.Sqrt(a), math.Sqrt(1-a))
}

func validCoordinates(lat, lon float64) bool {
	return !math.IsNaN(lat) && !math.IsNaN(lon) && !math.IsInf(lat, 0) && !math.IsInf(lon, 0) && lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180
}

func (s *Server) getNearbyPoints(lat, lon float64) []geoindex.Point {
	center := &geoindex.GeoPoint{
		Pid:  "",
		Plat: lat,
		Plon: lon,
	}

	return s.index.KNearest(
		center,
		maxSearchResults,
		geoindex.Km(maxSearchRadius), func(p geoindex.Point) bool {
			return true
		},
	)
}

// newGeoIndex returns a geo index with points loaded
func newGeoIndex(ctx context.Context, client *mongo.Client) (*geoindex.ClusteringIndex, error) {
	return loadGeoIndex(ctx, client.Database("geo-db").Collection("geo"))
}

func loadGeoIndex(ctx context.Context, collection *mongo.Collection) (index *geoindex.ClusteringIndex, err error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ctx, span := observability.StartDependency(ctx, "mongodb_geo_index_load", "mongodb", "mongodb-geo")
	started := time.Now()
	defer func() {
		defer span.End()
		observability.RecordError(span, err)
		if err != nil {
			logger := observability.Logger(ctx)
			logger.Error().Str("event", "dependency.failed").Str("operation", "mongodb_geo_index_load").
				Str("dependency.name", "mongodb-geo").Str("db.system.name", "mongodb").Str("error.type", observability.ErrorType(err)).
				Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not load geographic index")
		}
	}()
	cursor, err := collection.Find(ctx, bson.D{})
	if err != nil {
		return nil, err
	}
	// Cursor.All closes the cursor, including on failure.
	var points []*point
	if err = cursor.All(ctx, &points); err != nil {
		return nil, err
	}
	index = geoindex.NewClusteringIndex()
	for _, p := range points {
		if p == nil || p.Pid == "" || !validCoordinates(p.Plat, p.Plon) {
			return nil, fmt.Errorf("invalid geographic index record")
		}
		index.Add(p)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "geo.index.loaded").Str("operation", "load_index").Int("loaded_record_count", len(points)).
		Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Geographic index loaded")
	return index, nil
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
