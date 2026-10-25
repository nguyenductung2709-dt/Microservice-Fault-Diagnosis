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
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/attractions"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tune"
	"github.com/rs/zerolog/log"
)

func run(ctx context.Context, telemetry *observability.Runtime) error {
	tune.Init()

	log.Info().Str("event", "configuration.loading").Msg("Loading attractions configuration")
	jsonFile, err := os.Open("config.json")
	if err != nil {
		return fmt.Errorf("read attractions configuration: %w", err)
	}

	defer jsonFile.Close()

	byteValue, err := ioutil.ReadAll(jsonFile)
	if err != nil {
		return fmt.Errorf("read attractions configuration: %w", err)
	}

	var result map[string]string
	if err := json.Unmarshal(byteValue, &result); err != nil {
		return fmt.Errorf("decode attractions configuration: %w", err)
	}

	mongoClient, mongoClose, err := initializeDatabase(ctx, result["AttractionsMongoAddress"])
	if err != nil {
		return err
	}
	defer mongoClose()

	servPort, _ := strconv.Atoi(result["AttractionsPort"])
	servIP := result["AttractionsIP"]

	var (
		consulAddr = flag.String("consuladdr", result["consulAddress"], "Consul address")
	)
	flag.Parse()

	registry, err := registry.NewClient(*consulAddr)
	if err != nil {
		return fmt.Errorf("initialize attractions service discovery: %w", err)
	}
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "consul").Msg("Service discovery client initialized")

	srv := &attractions.Server{
		Port:           servPort,
		IpAddr:         servIP,
		TracerProvider: telemetry.TracerProvider,
		Registry:       registry,
		MongoClient:    mongoClient,
	}

	return srv.Run(ctx)
}

func main() {
	if err := observability.Run("attractions", run); err != nil {
		log.Error().Str("event", "service.exit").Str("error.type", observability.ErrorType(err)).Msg("Attractions service exited with an error")
		os.Exit(1)
	}
}
