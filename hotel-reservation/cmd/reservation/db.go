package main

import (
	"context"
	"fmt"
	"strconv"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/rs/zerolog/log"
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

func initializeDatabase(url string) (*mongo.Client, func()) {
	logger := log.With().Str("dependency.name", "mongodb-reservation").Logger()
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
	client, err := mongo.Connect(context.TODO(), opts)
	if err != nil {
		logger.Panic().Str("event", "dependency.client.failed").Str("error.type", observability.ErrorType(err)).Msg("Could not initialize reservation database client")
	}
	logger.Info().Str("event", "dependency.client.initialized").Msg("Reservation database client initialized")

	database := client.Database("reservation-db")
	resCollection := database.Collection("reservation")
	numCollection := database.Collection("number")

	// Seed only missing records: restarting must not consume another room for
	// the sample guest or create duplicate capacity documents.
	for _, booking := range newReservations {
		_, err = resCollection.UpdateOne(context.TODO(), booking, bson.M{"$setOnInsert": booking}, options.Update().SetUpsert(true))
		if err != nil {
			logger.Fatal().Str("event", "dependency.failed").Str("operation", "seed_reservations").Str("error.type", observability.ErrorType(err)).Msg("Could not seed reservation database")
		}
	}
	for _, capacity := range newNumbers {
		_, err = numCollection.UpdateOne(context.TODO(), bson.M{"hotelId": capacity.HotelId}, bson.M{"$setOnInsert": capacity}, options.Update().SetUpsert(true))
		if err != nil {
			logger.Fatal().Str("event", "dependency.failed").Str("operation", "seed_capacity").Str("error.type", observability.ErrorType(err)).Msg("Could not seed reservation capacity")
		}
	}
	logger.Info().Str("event", "database.seed.completed").Msg("Reservation seed data is ready")

	return client, func() {
		if err := client.Disconnect(context.TODO()); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect reservation database client")
		}
	}
}
