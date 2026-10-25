package main

import (
	"context"
	"crypto/sha256"
	"fmt"
	"strconv"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

type User struct {
	Username string `bson:"username"`
	Password string `bson:"password"`
}

func initializeDatabase(ctx context.Context, url string) (*mongo.Client, func(), error) {
	logger := observability.Logger(ctx)

	newUsers := []interface{}{}

	for i := 0; i <= 500; i++ {
		suffix := strconv.Itoa(i)

		password := ""
		for j := 0; j < 10; j++ {
			password += suffix
		}
		sum := sha256.Sum256([]byte(password))

		newUsers = append(newUsers, User{
			fmt.Sprintf("Cornell_%x", suffix),
			fmt.Sprintf("%x", sum),
		})
	}

	uri := fmt.Sprintf("mongodb://%s", url)

	opts := options.Client().ApplyURI(uri)
	client, err := mongo.Connect(ctx, opts)
	if err != nil {
		logger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-user").Str("operation", "mongodb_user_connect").Str("error.type", observability.ErrorType(err)).Msg("Could not initialize user database client")
		return nil, nil, fmt.Errorf("initialize user database client: %w", err)
	}
	logger.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "mongodb-user").Msg("User database client initialized")
	closeClient := func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := client.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("dependency.name", "mongodb-user").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect user database client")
		}
	}

	collection := client.Database("user-db").Collection("user")
	seedCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	seedCtx, span := observability.StartDependency(seedCtx, "mongodb_user_seed", "mongodb", "mongodb-user")
	started := time.Now()
	defer span.End()
	_, err = collection.InsertMany(seedCtx, newUsers)
	if err != nil {
		observability.RecordError(span, err)
		dependencyLogger := observability.Logger(seedCtx)
		dependencyLogger.Error().Str("event", "dependency.failed").Str("dependency.name", "mongodb-user").Str("operation", "mongodb_user_seed").
			Str("error.type", observability.ErrorType(err)).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not seed user data")
		closeClient()
		return nil, nil, fmt.Errorf("seed user data: %w", err)
	}
	dependencyLogger := observability.Logger(seedCtx)
	dependencyLogger.Info().Str("event", "database.seed.completed").Str("dependency.name", "mongodb-user").Int("seed_record_count", len(newUsers)).
		Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("User seed data is ready")
	return client, closeClient, nil
}
