package main

import (
	"context"
	"encoding/json"
	"flag"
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

	log.Info().Msg("Reading config...")
	jsonFile, err := os.Open("config.json")
	if err != nil {
		log.Error().Msgf("Got error while reading config: %v", err)
	}

	defer jsonFile.Close()

	byteValue, _ := ioutil.ReadAll(jsonFile)

	var result map[string]string
	json.Unmarshal([]byte(byteValue), &result)

	log.Info().Msg("Initializing DB connection...")
	mongoClient, mongoClose := initializeDatabase(result["RecommendMongoAddress"])
	defer mongoClose()

	servPort, _ := strconv.Atoi(result["RecommendPort"])
	servIP := result["RecommendIP"]

	var (
		consulAddr = flag.String("consuladdr", result["consulAddress"], "Consul address")
	)
	flag.Parse()

	log.Info().Msgf("Initializing consul agent [host: %v]...", *consulAddr)
	registry, err := registry.NewClient(*consulAddr)
	if err != nil {
		log.Panic().Msgf("Got error while initializing consul agent: %v", err)
	}
	log.Info().Msg("Consul agent initialized")

	srv := &recommendation.Server{
		Port:           servPort,
		IpAddr:         servIP,
		TracerProvider: telemetry.TracerProvider,
		Registry:       registry,
		MongoClient:    mongoClient,
	}

	log.Info().Msg("Starting server...")
	return srv.Run(ctx)
}

func main() {
	if err := observability.Run("recommendation", run); err != nil {
		log.Error().Err(err).Str("error.type", observability.ErrorType(err)).Msg("Service stopped")
		os.Exit(1)
	}
}
