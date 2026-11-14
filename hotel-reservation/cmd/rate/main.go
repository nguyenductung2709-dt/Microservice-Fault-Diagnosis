package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"strconv"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/rate"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tune"
	"github.com/rs/zerolog/log"
)

func run(ctx context.Context, telemetry *observability.Runtime) error {
	tune.Init()

	log.Info().Str("event", "configuration.loading").Msg("Loading rate configuration")
	byteValue, err := os.ReadFile("config.json")
	if err != nil {
		return fmt.Errorf("read rate configuration: %w", err)
	}

	var result map[string]string
	if err := json.Unmarshal(byteValue, &result); err != nil {
		return fmt.Errorf("decode rate configuration: %w", err)
	}

	mongoAddress := result["RateMongoAddress"]
	if value := os.Getenv("RATE_MONGO_ADDRESS"); value != "" {
		mongoAddress = value
	}
	mongoClient, mongoClose, err := initializeDatabase(ctx, mongoAddress)
	if err != nil {
		return err
	}
	defer mongoClose()

	memcAddress := result["RateMemcAddress"]
	if value := os.Getenv("RATE_MEMC_ADDRESS"); value != "" {
		memcAddress = value
	}
	memcClient := tune.NewMemCClient2(memcAddress)
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "memcached-rate").Msg("Rate cache client initialized")

	servPort, _ := strconv.Atoi(result["RatePort"])
	servIP := result["RateIP"]

	var (
		consulAddr = flag.String("consuladdr", result["consulAddress"], "Consul address")
	)
	flag.Parse()

	registry, err := registry.NewClient(*consulAddr)
	if err != nil {
		return fmt.Errorf("initialize rate service discovery: %w", err)
	}
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "consul").Msg("Service discovery client initialized")

	srv := &rate.Server{
		TracerProvider: telemetry.TracerProvider,
		Registry:       registry,
		Port:           servPort,
		IpAddr:         servIP,
		MongoClient:    mongoClient,
		MemcClient:     memcClient,
	}

	return srv.Run(ctx)
}

func main() {
	if err := observability.Run("rate", run); err != nil {
		log.Error().Str("event", "service.exit").Str("error.type", observability.ErrorType(err)).Msg("Rate service exited with an error")
		os.Exit(1)
	}
}
