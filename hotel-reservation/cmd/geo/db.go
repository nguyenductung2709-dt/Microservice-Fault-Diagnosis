package main

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

type point struct {
	Pid  string  `bson:"hotelId"`
	Plat float64 `bson:"lat"`
	Plon float64 `bson:"lon"`
}

func initializeDatabase(ctx context.Context, url string) (*mongo.Client, func(), error) {
	logger := observability.Logger(ctx)

	newPoints := []interface{}{
		point{"1", 37.7867, -122.4112},
		point{"2", 37.7854, -122.4005},
		point{"3", 37.7854, -122.4071},
		point{"4", 37.7936, -122.3930},
		point{"5", 37.7831, -122.4181},
		point{"6", 37.7863, -122.4015},
	}

	for i := 7; i <= 80; i++ {
		hotelID := strconv.Itoa(i)
		lat := 37.7835 + float64(i)/500.0*3
		lon := -122.41 + float64(i)/500.0*4

		newPoints = append(newPoints, point{hotelID, lat, lon})
	}

	uri := fmt.Sprintf("mongodb://%s", url)

	opts := options.Client().ApplyURI(uri)
	client, err := mongo.Connect(ctx, opts)
	if err != nil {
		return nil, nil, fmt.Errorf("initialize geo database client: %w", err)
	}
	logger.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "mongodb-geo").Msg("Geo database client initialized")
	closeClient := func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := client.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("dependency.name", "mongodb-geo").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect geo database client")
		}
	}

	collection := client.Database("geo-db").Collection("geo")
	seedCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	seedCtx, span := observability.StartDependency(seedCtx, "mongodb_geo_seed", "mongodb", "mongodb-geo")
	started := time.Now()
	defer span.End()
	// Repeated service restarts must not insert another copy of every hotel.
	for _, item := range newPoints {
		p := item.(point)
		_, err = collection.UpdateOne(seedCtx, bson.M{"hotelId": p.Pid}, bson.M{"$setOnInsert": p}, options.Update().SetUpsert(true))
		if err != nil {
			observability.RecordError(span, err)
			dependencyLogger := observability.Logger(seedCtx)
			dependencyLogger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-geo").Str("operation", "mongodb_geo_seed").
				Str("error.type", observability.ErrorType(err)).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not seed geographic data")
			closeClient()
			return nil, nil, fmt.Errorf("seed geographic data: %w", err)
		}
	}
	logger.Info().Str("event", "database.seed.completed").Str("dependency.name", "mongodb-geo").Int("seed_record_count", len(newPoints)).Msg("Geographic seed data is ready")
	return client, closeClient, nil
}
