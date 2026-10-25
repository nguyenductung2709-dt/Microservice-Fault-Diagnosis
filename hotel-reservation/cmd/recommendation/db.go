package main

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

type Hotel struct {
	HId    string  `bson:"hotelId"`
	HLat   float64 `bson:"lat"`
	HLon   float64 `bson:"lon"`
	HRate  float64 `bson:"rate"`
	HPrice float64 `bson:"price"`
}

func initializeDatabase(ctx context.Context, url string) (*mongo.Client, func(), error) {
	logger := observability.Logger(ctx)

	newHotels := []interface{}{
		Hotel{"1", 37.7867, -122.4112, 109.00, 150.00},
		Hotel{"2", 37.7854, -122.4005, 139.00, 120.00},
		Hotel{"3", 37.7834, -122.4071, 109.00, 190.00},
		Hotel{"4", 37.7936, -122.3930, 129.00, 160.00},
		Hotel{"5", 37.7831, -122.4181, 119.00, 140.00},
		Hotel{"6", 37.7863, -122.4015, 149.00, 200.00},
	}

	for i := 7; i <= 80; i++ {
		rate := 135.00
		rateInc := 179.00
		hotelID := strconv.Itoa(i)
		lat := 37.7835 + float64(i)/500.0*3
		lon := -122.41 + float64(i)/500.0*4

		if i%3 == 0 {
			switch i % 5 {
			case 1:
				rate = 120.00
				rateInc = 140.00
			case 2:
				rate = 124.00
				rateInc = 144.00
			case 3:
				rate = 132.00
				rateInc = 158.00
			case 4:
				rate = 232.00
				rateInc = 258.00
			default:
				rate = 109.00
				rateInc = 123.17
			}
		}

		newHotels = append(
			newHotels,
			Hotel{hotelID, lat, lon, rate, rateInc},
		)
	}

	uri := fmt.Sprintf("mongodb://%s", url)

	opts := options.Client().ApplyURI(uri)
	client, err := mongo.Connect(ctx, opts)
	if err != nil {
		logger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-recommendation").Str("operation", "mongodb_recommendation_connect").Str("error.type", observability.ErrorType(err)).Msg("Could not initialize recommendation database client")
		return nil, nil, fmt.Errorf("initialize recommendation database client: %w", err)
	}
	logger.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "mongodb-recommendation").Msg("Recommendation database client initialized")
	closeClient := func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := client.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("dependency.name", "mongodb-recommendation").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect recommendation database client")
		}
	}

	collection := client.Database("recommendation-db").Collection("recommendation")
	seedCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	seedCtx, span := observability.StartDependency(seedCtx, "mongodb_recommendation_seed", "mongodb", "mongodb-recommendation")
	started := time.Now()
	defer span.End()
	_, err = collection.InsertMany(seedCtx, newHotels)
	if err != nil {
		observability.RecordError(span, err)
		dependencyLogger := observability.Logger(seedCtx)
		dependencyLogger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-recommendation").Str("operation", "mongodb_recommendation_seed").
			Str("error.type", observability.ErrorType(err)).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not seed recommendation data")
		closeClient()
		return nil, nil, fmt.Errorf("seed recommendation data: %w", err)
	}
	dependencyLogger := observability.Logger(seedCtx)
	dependencyLogger.Info().Str("event", "database.seed.completed").Str("dependency.name", "mongodb-recommendation").Int("seed_record_count", len(newHotels)).
		Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Recommendation seed data is ready")
	return client, closeClient, nil
}
