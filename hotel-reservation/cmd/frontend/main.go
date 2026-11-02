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
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/frontend"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tune"
	"github.com/rs/zerolog/log"
)

func run(ctx context.Context, telemetry *observability.Runtime) error {
	tune.Init()

	log.Info().Msg("Reading config...")
	byteValue, err := os.ReadFile("config.json")
	if err != nil {
		return fmt.Errorf("read frontend configuration: %w", err)
	}
	var result map[string]string
	if err := json.Unmarshal(byteValue, &result); err != nil {
		return fmt.Errorf("decode frontend configuration: %w", err)
	}

	servPort, _ := strconv.Atoi(result["FrontendPort"])
	servIP := result["FrontendIP"]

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

	srv := &frontend.Server{
		Registry:       registry,
		TracerProvider: telemetry.TracerProvider,
		IpAddr:         servIP,
		ConsulAddr:     *consulAddr,
		Port:           servPort,
	}

	log.Info().Msg("Starting server...")
	return srv.Run(ctx)
}

func main() {
	if err := observability.Run("frontend", run); err != nil {
		log.Error().Err(err).Str("error.type", observability.ErrorType(err)).Msg("Service stopped")
		os.Exit(1)
	}
}
