package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io/ioutil"
	"os"
	"strconv"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/review"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tune"
	"github.com/rs/zerolog/log"
)

func run(ctx context.Context, telemetry *observability.Runtime) error {
	tune.Init()

	log.Info().Str("event", "configuration.loading").Msg("Loading review configuration")
	jsonFile, err := os.Open("config.json")
	if err != nil {
		return fmt.Errorf("read review configuration: %w", err)
	}

	defer jsonFile.Close()

	byteValue, err := ioutil.ReadAll(jsonFile)
	if err != nil {
		return fmt.Errorf("read review configuration: %w", err)
	}

	var result map[string]string
	if err := json.Unmarshal(byteValue, &result); err != nil {
		return fmt.Errorf("decode review configuration: %w", err)
	}

	mongoClient, mongoClose, err := initializeDatabase(ctx, result["ReviewMongoAddress"])
	if err != nil {
		return err
	}
	defer mongoClose()

	memcClient := tune.NewMemCClient2(result["ReviewMemcAddress"])
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "memcached-review").Msg("Review cache client initialized")

	servPort, _ := strconv.Atoi(result["ReviewPort"])
	servIP := result["ReviewIP"]

	var (
		consulAddr = flag.String("consuladdr", result["consulAddress"], "Consul address")
	)
	flag.Parse()

	registry, err := registry.NewClient(*consulAddr)
	if err != nil {
		return fmt.Errorf("initialize review service discovery: %w", err)
	}
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "consul").Msg("Service discovery client initialized")

	srv := &review.Server{
		Port:           servPort,
		IpAddr:         servIP,
		TracerProvider: telemetry.TracerProvider,
		Registry:       registry,
		MongoClient:    mongoClient,
		MemcClient:     memcClient,
	}

	return srv.Run(ctx)
}

func main() {
	if err := observability.Run("review", run); err != nil {
		log.Error().Str("event", "service.exit").Str("error.type", observability.ErrorType(err)).Msg("Review service exited with an error")
		os.Exit(1)
	}
}
