package main

import (
	"context"
	"fmt"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"time"
)

type Restaurant struct {
	RestaurantId   string  `bson:"restaurantId"`
	RLat           float64 `bson:"lat"`
	RLon           float64 `bson:"lon"`
	RestaurantName string  `bson:"restaurantName"`
	Rating         float32 `bson:"rating"`
	Type           string  `bson:"type"`
}

type Museum struct {
	MuseumId   string  `bson:"museumId"`
	MLat       float64 `bson:"lat"`
	MLon       float64 `bson:"lon"`
	MuseumName string  `bson:"museumName"`
	Type       string  `bson:"type"`
}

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

	newRestaurants := []interface{}{
		&Restaurant{"1", 37.7867, -122.4112, "R1", 3.5, "fusion"},
		&Restaurant{"2", 37.7857, -122.4012, "R2", 3.9, "italian"},
		&Restaurant{"3", 37.7847, -122.3912, "R3", 4.5, "sushi"},
		&Restaurant{"4", 37.7862, -122.4212, "R4", 3.2, "sushi"},
		&Restaurant{"5", 37.7839, -122.4052, "R5", 4.9, "fusion"},
		&Restaurant{"6", 37.7831, -122.3812, "R6", 4.1, "american"},
	}

	newMuseums := []interface{}{
		&Museum{"1", 35.7867, -122.4112, "M1", "history"},
		&Museum{"2", 36.7867, -122.5112, "M2", "history"},
		&Museum{"3", 38.7867, -122.4612, "M3", "nature"},
		&Museum{"4", 37.7867, -122.4912, "M4", "nature"},
		&Museum{"5", 36.9867, -122.4212, "M5", "nature"},
		&Museum{"6", 37.3867, -122.5012, "M6", "technology"},
	}

	uri := fmt.Sprintf("mongodb://%s", url)

	opts := options.Client().ApplyURI(uri)
	client, err := mongo.Connect(ctx, opts)
	if err != nil {
		logger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-attractions").Str("operation", "mongodb_attractions_connect").Str("error.type", observability.ErrorType(err)).Msg("Could not initialize attractions database client")
		return nil, nil, fmt.Errorf("initialize attractions database client: %w", err)
	}
	logger.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "mongodb-attractions").Msg("Attractions database client initialized")
	closeClient := func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := client.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("dependency.name", "mongodb-attractions").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect attractions database client")
		}
	}

	for _, seed := range []struct {
		category string
		rows     []interface{}
	}{
		{"hotels", newPoints}, {"restaurants", newRestaurants}, {"museums", newMuseums},
	} {
		if err := seedCollection(ctx, client.Database("attractions-db").Collection(seed.category), seed.category, seed.rows); err != nil {
			closeClient()
			return nil, nil, fmt.Errorf("seed attractions data: %w", err)
		}
	}
	return client, closeClient, nil
}

func seedCollection(ctx context.Context, collection *mongo.Collection, category string, rows []interface{}) error {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ctx, span := observability.StartDependency(ctx, "mongodb_attractions_seed", "mongodb", "mongodb-attractions")
	defer span.End()
	started := time.Now()
	_, err := collection.InsertMany(ctx, rows)
	observability.RecordError(span, err)
	logger := observability.Logger(ctx)
	if err != nil {
		logger.Error().Str("event", "dependency.failed").Str("operation", "mongodb_attractions_seed").Str("dependency.name", "mongodb-attractions").
			Str("attraction.category", category).Str("error.type", observability.ErrorType(err)).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not seed attractions data")
		return err
	}
	logger.Info().Str("event", "database.seed.completed").Str("dependency.name", "mongodb-attractions").Str("attraction.category", category).
		Int("seed_record_count", len(rows)).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Attractions seed data is ready")
	return nil
}
