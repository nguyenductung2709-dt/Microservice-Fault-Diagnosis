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
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/attractions"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tune"

	"github.com/rs/zerolog/log"
	// "github.com/bradfitz/gomemcache/memcache"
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

	log.Info().Msgf("Read database URL: %v", result["AttractionsMongoAddress"])
	log.Info().Msg("Initializing DB connection...")
	mongo_session, mongoClose := initializeDatabase(result["AttractionsMongoAddress"])
	defer mongoClose()
	log.Info().Msg("Successfull")

	// log.Info().Msgf("Read attractions memcashed address: %v", result["AttractionsMemcAddress"])
	// log.Info().Msg("Initializing Memcashed client...")
	// memc_client := memcache.New(result["AttractionsMemcAddress"])
	// memc_client.Timeout = time.Second * 2
	// memc_client.MaxIdleConns = 512
	// memc_client := tune.NewMemCClient2(result["AttractionsMemcAddress"])
	// log.Info().Msg("Successfull")

	serv_port, _ := strconv.Atoi(result["AttractionsPort"])
	serv_ip := result["AttractionsIP"]
	log.Info().Msgf("Read target port: %v", serv_port)
	log.Info().Msgf("Read consul address: %v", result["consulAddress"])

	var (
		// port       = flag.Int("port", 8081, "The server port")
		consuladdr = flag.String("consuladdr", result["consulAddress"], "Consul address")
	)
	flag.Parse()

	log.Info().Msgf("Initializing consul agent [host: %v]...", *consuladdr)
	registry, err := registry.NewClient(*consuladdr)
	if err != nil {
		log.Panic().Msgf("Got error while initializing consul agent: %v", err)
	}
	log.Info().Msg("Consul agent initialized")

	srv := attractions.Server{
		TracerProvider: telemetry.TracerProvider,
		// Port:     *port,
		Registry:    registry,
		Port:        serv_port,
		IpAddr:      serv_ip,
		MongoClient: mongo_session,
	}

	log.Info().Msg("Starting server...")
	return srv.Run(ctx)
}

func main() {
	if err := observability.Run("attractions", run); err != nil {
		log.Error().Err(err).Str("error.type", observability.ErrorType(err)).Msg("Service stopped")
		os.Exit(1)
	}
}
