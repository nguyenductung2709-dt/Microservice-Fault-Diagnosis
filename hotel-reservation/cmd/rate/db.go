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

type RoomType struct {
	BookableRate       float64 `bson:"bookableRate"`
	Code               string  `bson:"code"`
	RoomDescription    string  `bson:"roomDescription"`
	TotalRate          float64 `bson:"totalRate"`
	TotalRateInclusive float64 `bson:"totalRateInclusive"`
}

type RatePlan struct {
	HotelId  string    `bson:"hotelId"`
	Code     string    `bson:"code"`
	InDate   string    `bson:"inDate"`
	OutDate  string    `bson:"outDate"`
	RoomType *RoomType `bson:"roomType"`
}

func initializeDatabase(ctx context.Context, url string) (*mongo.Client, func(), error) {
	logger := observability.Logger(ctx)

	newRatePlans := []interface{}{
		RatePlan{
			"1",
			"RACK",
			"2015-04-09",
			"2015-04-10",
			&RoomType{
				109.00,
				"KNG",
				"King sized bed",
				109.00,
				123.17,
			},
		},
		RatePlan{
			"2",
			"RACK",
			"2015-04-09",
			"2015-04-10",
			&RoomType{
				139.00,
				"QN",
				"Queen sized bed",
				139.00,
				153.09,
			},
		},
		RatePlan{
			"3",
			"RACK",
			"2015-04-09",
			"2015-04-10",
			&RoomType{
				109.00,
				"KNG",
				"King sized bed",
				109.00,
				123.17,
			},
		},
	}

	for i := 7; i <= 80; i++ {
		if i%3 != 0 {
			continue
		}

		hotelID := strconv.Itoa(i)

		endDate := "2015-04-"
		if i%2 == 0 {
			endDate = fmt.Sprintf("%s17", endDate)
		} else {
			endDate = fmt.Sprintf("%s24", endDate)
		}

		rate := 109.00
		rateInc := 123.17
		if i%5 == 1 {
			rate = 120.00
			rateInc = 140.00
		} else if i%5 == 2 {
			rate = 124.00
			rateInc = 144.00
		} else if i%5 == 3 {
			rate = 132.00
			rateInc = 158.00
		} else if i%5 == 4 {
			rate = 232.00
			rateInc = 258.00
		}

		newRatePlans = append(
			newRatePlans,
			RatePlan{
				hotelID,
				"RACK",
				"2015-04-09",
				endDate,
				&RoomType{
					rate,
					"KNG",
					"King sized bed",
					rate,
					rateInc,
				},
			},
		)
	}

	uri := fmt.Sprintf("mongodb://%s", url)
	client, err := mongo.Connect(ctx, options.Client().ApplyURI(uri))
	if err != nil {
		return nil, nil, fmt.Errorf("initialize rate database client: %w", err)
	}
	logger.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "mongodb-rate").Msg("Rate database client initialized")
	closeClient := func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := client.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("dependency.name", "mongodb-rate").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect rate database client")
		}
	}
	seedCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	seedCtx, span := observability.StartDependency(seedCtx, "mongodb_rate_seed", "mongodb", "mongodb-rate")
	defer span.End()
	started := time.Now()
	collection := client.Database("rate-db").Collection("inventory")
	// A restart must not add another copy of the same seeded rate plan.
	for _, item := range newRatePlans {
		plan := item.(RatePlan)
		filter := bson.M{"hotelId": plan.HotelId, "code": plan.Code, "inDate": plan.InDate, "outDate": plan.OutDate}
		_, err := collection.UpdateOne(seedCtx, filter, bson.M{"$setOnInsert": plan}, options.Update().SetUpsert(true))
		if err != nil {
			observability.RecordError(span, err)
			dependencyLogger := observability.Logger(seedCtx)
			dependencyLogger.Error().Str("event", "dependency.failed").Str("operation", "mongodb_rate_seed").Str("dependency.name", "mongodb-rate").
				Str("error.type", observability.ErrorType(err)).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not seed rate data")
			closeClient()
			return nil, nil, fmt.Errorf("seed rate data: %w", err)
		}
	}
	logger.Info().Str("event", "database.seed.completed").Str("dependency.name", "mongodb-rate").Int("seed_record_count", len(newRatePlans)).Msg("Rate seed data is ready")
	return client, closeClient, nil
}
