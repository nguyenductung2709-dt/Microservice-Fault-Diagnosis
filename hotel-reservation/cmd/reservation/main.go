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
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/reservation"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tune"
	"github.com/rs/zerolog/log"
)

func run(ctx context.Context, telemetry *observability.Runtime) error {
	tune.Init()

	log.Info().Str("event", "configuration.loading").Msg("Loading reservation configuration")
	jsonFile, err := os.Open("config.json")
	if err != nil {
		return fmt.Errorf("read reservation configuration: %w", err)
	}

	defer jsonFile.Close()

	byteValue, err := ioutil.ReadAll(jsonFile)
	if err != nil {
		return fmt.Errorf("read reservation configuration: %w", err)
	}

	var result map[string]string
	if err := json.Unmarshal(byteValue, &result); err != nil {
		return fmt.Errorf("decode reservation configuration: %w", err)
	}
	mongoClient, mongoClose, err := initializeDatabase(ctx, result["ReserveMongoAddress"])
	if err != nil {
		return err
	}
	defer mongoClose()

	memcClient := tune.NewMemCClient2(result["ReserveMemcAddress"])
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "memcached-reserve").Msg("Reservation cache client initialized")

	servPort, _ := strconv.Atoi(result["ReservePort"])
	servIP := result["ReserveIP"]

	var (
		consulAddr = flag.String("consuladdr", result["consulAddress"], "Consul address")
	)
	flag.Parse()

	registry, err := registry.NewClient(*consulAddr)
	if err != nil {
		return fmt.Errorf("initialize reservation service discovery: %w", err)
	}
	log.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "consul").Msg("Service discovery client initialized")

	srv := &reservation.Server{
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
	if err := observability.Run("reservation", run); err != nil {
		log.Error().Str("event", "service.exit").Str("error.type", observability.ErrorType(err)).Msg("Reservation service exited with an error")
		os.Exit(1)
	}
}
