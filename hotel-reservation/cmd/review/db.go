package main

import (
	"context"
	"fmt"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"time"
)

type Review struct {
	ReviewId    string  `bson:"reviewId"`
	HotelId     string  `bson:"hotelId"`
	Name        string  `bson:"name"`
	Rating      float32 `bson:"rating"`
	Description string  `bson:"description"`
	Image       *Image  `bson:"images"`
}

type Image struct {
	Url     string `bson:"url"`
	Default bool   `bson:"default"`
}

func initializeDatabase(ctx context.Context, url string) (*mongo.Client, func(), error) {
	logger := observability.Logger(ctx)

	newReviews := []interface{}{
		&Review{
			"1",
			"1",
			"Person 1",
			3.4,
			"A 6-minute walk from Union Square and 4 minutes from a Muni Metro station, this luxury hotel designed by Philippe Starck features an artsy furniture collection in the lobby, including work by Salvador Dali.",
			&Image{
				"some url",
				false}},
		&Review{
			"2",
			"1",
			"Person 2",
			4.4,
			"A 6-minute walk from Union Square and 4 minutes from a Muni Metro station, this luxury hotel designed by Philippe Starck features an artsy furniture collection in the lobby, including work by Salvador Dali.",
			&Image{
				"some url",
				false}},
		&Review{
			"3",
			"1",
			"Person 3",
			4.2,
			"A 6-minute walk from Union Square and 4 minutes from a Muni Metro station, this luxury hotel designed by Philippe Starck features an artsy furniture collection in the lobby, including work by Salvador Dali.",
			&Image{
				"some url",
				false}},
		&Review{
			"4",
			"1",
			"Person 4",
			3.9,
			"A 6-minute walk from Union Square and 4 minutes from a Muni Metro station, this luxury hotel designed by Philippe Starck features an artsy furniture collection in the lobby, including work by Salvador Dali.",
			&Image{
				"some url",
				false}},
		&Review{
			"5",
			"2",
			"Person 5",
			4.2,
			"A 6-minute walk from Union Square and 4 minutes from a Muni Metro station, this luxury hotel designed by Philippe Starck features an artsy furniture collection in the lobby, including work by Salvador Dali.",
			&Image{
				"some url",
				false}},
		&Review{
			"6",
			"2",
			"Person 6",
			3.7,
			"A 6-minute walk from Union Square and 4 minutes from a Muni Metro station, this luxury hotel designed by Philippe Starck features an artsy furniture collection in the lobby, including work by Salvador Dali.",
			&Image{
				"some url",
				false}},
	}

	uri := fmt.Sprintf("mongodb://%s", url)

	opts := options.Client().ApplyURI(uri)
	client, err := mongo.Connect(ctx, opts)
	if err != nil {
		logger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-review").Str("operation", "mongodb_review_connect").Str("error.type", observability.ErrorType(err)).Msg("Could not initialize review database client")
		return nil, nil, fmt.Errorf("initialize review database client: %w", err)
	}
	logger.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "mongodb-review").Msg("Review database client initialized")
	closeClient := func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := client.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("dependency.name", "mongodb-review").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect review database client")
		}
	}

	collection := client.Database("review-db").Collection("reviews")
	seedCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	seedCtx, span := observability.StartDependency(seedCtx, "mongodb_review_seed", "mongodb", "mongodb-review")
	started := time.Now()
	defer span.End()
	_, err = collection.InsertMany(seedCtx, newReviews)
	if err != nil {
		observability.RecordError(span, err)
		dependencyLogger := observability.Logger(seedCtx)
		dependencyLogger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-review").Str("operation", "mongodb_review_seed").
			Str("error.type", observability.ErrorType(err)).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not seed review data")
		closeClient()
		return nil, nil, fmt.Errorf("seed review data: %w", err)
	}
	dependencyLogger := observability.Logger(seedCtx)
	dependencyLogger.Info().Str("event", "database.seed.completed").Str("dependency.name", "mongodb-review").Int("seed_record_count", len(newReviews)).
		Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Review seed data is ready")
	return client, closeClient, nil
}
