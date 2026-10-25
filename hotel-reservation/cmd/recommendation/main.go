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
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/recommendation"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tune"
	"github.com/rs/zerolog/log"
)

func run(ctx context.Context, telemetry *observability.Runtime) error {
	tune.Init()

	log.Info().Str("event", "configuration.loading").Msg("Loading recommendation configuration")
	jsonFile, err := os.Open("config.json")
	if err != nil {
		return fmt.Errorf("read recommendation configuration: %w", err)
	}

	defer jsonFile.Close()

	byteValue, err := ioutil.ReadAll(jsonFile)
	if err != nil {
		return fmt.Errorf("read recommendation configuration: %w", err)
	}

	var result map[string]string
	if err := json.Unmarshal(byteValue, &result); err != nil {
		return fmt.Errorf("decode recommendation configuration: %w", err)
	}

	mongoClient, mongoClose, err := initializeDatabase(ctx, result["RecommendMongoAddress"])
	if err != nil {
		return err
	}
	defer mongoClose()

	servPort, _ := strconv.Atoi(result["RecommendPort"])
	servIP := result["RecommendIP"]

	var (
		consulAddr = flag.String("consuladdr", result["consulAddress"], "Consul address")
	)
	flag.Parse()

	registry, err := registry.NewClient(*consulAddr)
	if err != nil {
		return fmt.Errorf("initialize recommendation service discovery: %w", err)
	}
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "consul").Msg("Service discovery client initialized")

	srv := &recommendation.Server{
		Port:           servPort,
		IpAddr:         servIP,
		TracerProvider: telemetry.TracerProvider,
		Registry:       registry,
		MongoClient:    mongoClient,
	}

	return srv.Run(ctx)
}

func main() {
	if err := observability.Run("recommendation", run); err != nil {
		log.Error().Str("event", "service.exit").Str("error.type", observability.ErrorType(err)).Msg("Recommendation service exited with an error")
		os.Exit(1)
	}
}
