package attractions

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/hailocab/go-geoindex"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type hotelStore interface {
	hotel(context.Context, string) (point, error)
}

type mongoHotelStore struct{ collection *mongo.Collection }

func (s mongoHotelStore) hotel(ctx context.Context, id string) (point, error) {
	cursor, err := s.collection.Find(ctx, bson.M{"hotelId": id})
	if err != nil {
		return point{}, err
	}
	// Cursor.All closes the cursor, including on failure.
	var hotels []point
	if err := cursor.All(ctx, &hotels); err != nil {
		return point{}, err
	}
	if len(hotels) == 0 {
		return point{}, mongo.ErrNoDocuments
	}
	// Preserve the existing choice when seed data contains duplicate hotel IDs.
	return hotels[len(hotels)-1], nil
}

func (s *Server) loadHotel(ctx context.Context, operation, category, id string) (hotel point, err error) {
	ctx, finish := attractionsDependency(ctx, operation, category)
	defer func() { finish(err) }()
	if err := ctx.Err(); err != nil {
		return point{}, err
	}
	store := s.store
	if store == nil {
		if s.MongoClient == nil {
			return point{}, status.Error(codes.Unavailable, "attractions database is not initialized")
		}
		store = mongoHotelStore{s.MongoClient.Database("attractions-db").Collection("hotels")}
	}
	hotel, err = store.hotel(ctx, id)
	if err != nil {
		return point{}, err
	}
	if hotel.Pid != id || !validCoordinates(hotel.Plat, hotel.Plon) {
		return point{}, errors.New("invalid hotel location record")
	}
	return hotel, nil
}

func attractionsDependency(ctx context.Context, operation, category string) (context.Context, func(error)) {
	ctx, span := observability.StartDependency(ctx, operation, "mongodb", "mongodb-attractions")
	started := time.Now()
	return ctx, func(err error) {
		defer span.End()
		observability.RecordError(span, err)
		if err == nil || errors.Is(err, mongo.ErrNoDocuments) {
			return
		}
		level := zerolog.ErrorLevel
		if observability.ErrorType(err) == "canceled" {
			level = zerolog.InfoLevel
		}
		logger := observability.Logger(ctx)
		logger.WithLevel(level).Str("event", "dependency.failed").Str("operation", operation).Str("attraction.category", category).
			Str("dependency.name", "mongodb-attractions").Str("db.system.name", "mongodb").Str("error.type", observability.ErrorType(err)).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Attractions database operation failed")
	}
}

// Only index fields are decoded: names, ratings, descriptions and other
// attraction details are neither needed for spatial search nor logged.
type indexRecord struct {
	HotelID      string  `bson:"hotelId"`
	RestaurantID string  `bson:"restaurantId"`
	MuseumID     string  `bson:"museumId"`
	CinemaID     string  `bson:"cinemaId"`
	Lat          float64 `bson:"lat"`
	Lon          float64 `bson:"lon"`
}

func loadAttractionIndex(ctx context.Context, collection *mongo.Collection, category string) (index *geoindex.ClusteringIndex, err error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ctx, finish := attractionsDependency(ctx, "mongodb_attractions_index_load", category)
	defer func() { finish(err) }()
	started := time.Now()
	cursor, err := collection.Find(ctx, bson.D{})
	if err != nil {
		return nil, err
	}
	// Cursor.All closes the cursor, including on failure.
	var rows []indexRecord
	if err = cursor.All(ctx, &rows); err != nil {
		return nil, err
	}
	loaded := geoindex.NewClusteringIndex()
	for _, row := range rows {
		var id string
		switch category {
		case "hotels":
			id = row.HotelID
		case "restaurants":
			id = row.RestaurantID
		case "museums":
			id = row.MuseumID
		case "cinemas":
			id = row.CinemaID
		}
		if id == "" || !validCoordinates(row.Lat, row.Lon) {
			return nil, fmt.Errorf("invalid attractions index record")
		}
		loaded.Add(&geoindex.GeoPoint{Pid: id, Plat: row.Lat, Plon: row.Lon})
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "attractions.index.loaded").Str("operation", "mongodb_attractions_index_load").Str("attraction.category", category).
		Str("dependency.name", "mongodb-attractions").Int("loaded_record_count", len(rows)).Str("outcome", "success").
		Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Attractions spatial index loaded")
	return loaded, nil
}

func attractionsRPCError(err error) error {
	code := codes.Internal
	switch observability.ErrorType(err) {
	case "timeout":
		code = codes.DeadlineExceeded
	case "canceled":
		code = codes.Canceled
	case "unavailable":
		code = codes.Unavailable
	}
	return status.Error(code, "could not load nearby attractions")
}
