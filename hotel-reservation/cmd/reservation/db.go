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

type Reservation struct {
	HotelId      string `bson:"hotelId"`
	CustomerName string `bson:"customerName"`
	InDate       string `bson:"inDate"`
	OutDate      string `bson:"outDate"`
	Number       int    `bson:"number"`
}

type Number struct {
	HotelId string `bson:"hotelId"`
	Number  int    `bson:"numberOfRoom"`
}

func initializeDatabase(ctx context.Context, url string) (client *mongo.Client, closeClient func(), err error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ctx, span := observability.StartDependency(ctx, "mongodb_reservation_seed", "mongodb", "mongodb-reservation")
	defer span.End()
	logger := observability.Logger(ctx)
	logger = logger.With().Str("dependency.name", "mongodb-reservation").Logger()
	started := time.Now()
	operation := "mongodb_reservation_connect"
	defer func() {
		if err != nil {
			observability.RecordError(span, err)
			logger.Error().Str("event", "dependency.failed").Str("operation", operation).
				Str("error.type", observability.ErrorType(err)).
				Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not initialize reservation data")
		}
	}()
	logger.Debug().Str("event", "database.seed.started").Msg("Preparing reservation seed data")

	newReservations := []Reservation{
		Reservation{"4", "Alice", "2015-04-09", "2015-04-10", 1},
	}

	newNumbers := []Number{
		Number{"1", 200},
		Number{"2", 200},
		Number{"3", 200},
		Number{"4", 200},
		Number{"5", 200},
		Number{"6", 200},
	}

	for i := 7; i <= 80; i++ {
		hotelID := strconv.Itoa(i)

		roomNumber := 200
		if i%3 == 1 {
			roomNumber = 300
		} else if i%3 == 2 {
			roomNumber = 250
		}

		newNumbers = append(newNumbers, Number{hotelID, roomNumber})
	}

	uri := fmt.Sprintf("mongodb://%s", url)

	opts := options.Client().ApplyURI(uri)
	client, err = mongo.Connect(ctx, opts)
	if err != nil {
		return nil, nil, fmt.Errorf("initialize reservation database client: %w", err)
	}
	connectedClient := client
	closeClient = func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := connectedClient.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect reservation database client")
		}
	}
	logger.Info().Str("event", "dependency.client.initialized").Msg("Reservation database client initialized")

	database := client.Database("reservation-db")
	resCollection := database.Collection("reservation")
	numCollection := database.Collection("number")

	// Seed only missing records: restarting must not consume another room for
	// the sample guest or create duplicate capacity documents.
	operation = "seed_reservations"
	for _, booking := range newReservations {
		_, err = resCollection.UpdateOne(ctx, booking, bson.M{"$setOnInsert": booking}, options.Update().SetUpsert(true))
		if err != nil {
			closeClient()
			return nil, nil, fmt.Errorf("seed reservation database: %w", err)
		}
	}
	operation = "seed_capacity"
	for _, capacity := range newNumbers {
		_, err = numCollection.UpdateOne(ctx, bson.M{"hotelId": capacity.HotelId}, bson.M{"$setOnInsert": capacity}, options.Update().SetUpsert(true))
		if err != nil {
			closeClient()
			return nil, nil, fmt.Errorf("seed reservation capacity: %w", err)
		}
	}
	logger.Info().Str("event", "database.seed.completed").Str("operation", "mongodb_reservation_seed").
		Int("seed_record_count", len(newReservations)+len(newNumbers)).
		Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Reservation seed data is ready")
	return client, closeClient, nil
}
