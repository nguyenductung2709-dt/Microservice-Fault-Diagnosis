package reservation

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/reservation/proto"
	"github.com/google/uuid"
	"github.com/rs/zerolog/log"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
)

// Run explicitly with real dependencies. Bookings are confined to a unique DB;
// failures use a closed local port, without stopping the application's services.
func TestReservationLogScenariosIntegration(t *testing.T) {
	addr, cacheAddr := os.Getenv("RESERVATION_TEST_MONGO_ADDR"), os.Getenv("RESERVATION_TEST_MEMC_ADDR")
	if addr == "" || cacheAddr == "" {
		t.Skip("requires RESERVATION_TEST_MONGO_ADDR and RESERVATION_TEST_MEMC_ADDR")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	runtime, err := observability.Init(ctx, "reservation")
	if err != nil {
		t.Fatal(err)
	}
	previous := log.Logger
	log.Logger = runtime.Logger
	defer func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := runtime.TracerProvider.Shutdown(shutdown); err != nil {
			t.Error(err)
		}
		log.Logger = previous
	}()
	mongoClient, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+addr))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := mongoClient.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	db := mongoClient.Database("reservation_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	if _, err := db.Collection("number").InsertOne(ctx, bson.M{"hotelId": "1", "numberOfRoom": 2}); err != nil {
		t.Fatal(err)
	}
	s := &Server{store: mongoReservationStore{db: db}, cache: memcache.New(cacheAddr)}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(observability.GRPCServerOption(runtime.TracerProvider))
	pb.RegisterReservationServer(server, s)
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
			t.Errorf("serve gRPC: %v", err)
		}
	}()
	defer func() { server.GracefulStop(); <-stopped }()
	connection, err := grpc.NewClient(listener.Addr().String(), grpc.WithTransportCredentials(insecure.NewCredentials()), observability.GRPCClientOption(runtime.TracerProvider))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := connection.Close(); err != nil {
			t.Error(err)
		}
	}()
	client := pb.NewReservationClient(connection)
	invoke := func(label, in, out string, rooms int32, expected codes.Code, accepted bool) {
		t.Helper()
		req := request(in, out, rooms)
		req.CustomerName = "DO-NOT-LOG-THIS-GUEST"
		result, err := client.MakeReservation(ctx, req)
		if status.Code(err) != expected {
			t.Fatalf("%s: code=%s want=%s", label, status.Code(err), expected)
		}
		gotAccepted := result != nil && len(result.HotelId) > 0
		if gotAccepted != accepted {
			t.Fatalf("%s: accepted=%v want=%v", label, gotAccepted, accepted)
		}
		encoded, _ := json.Marshal(map[string]any{"case": label, "grpc_code": status.Code(err).String(), "accepted": gotAccepted})
		t.Logf("SCENARIO %s", encoded)
	}
	invoke("successful_booking", "2030-06-01", "2030-06-03", 2, codes.OK, true)
	invoke("sold_out", "2030-06-01", "2030-06-03", 1, codes.OK, false)
	invoke("invalid_dates", "INVALID-DATE-DO-NOT-LOG", "2030-06-03", 1, codes.InvalidArgument, false)
	// Reserve a port and close it: real network calls fail with connection refused.
	closed, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	closedAddr := closed.Addr().String()
	if err := closed.Close(); err != nil {
		t.Fatal(err)
	}
	s.cache = memcache.New(closedAddr)
	invoke("cache_connection_refused", "2030-07-01", "2030-07-02", 1, codes.OK, true)
	broken, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+closedAddr).SetServerSelectionTimeout(150*time.Millisecond))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := broken.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	s.store = mongoReservationStore{db: broken.Database(db.Name())}
	invoke("mongo_unreachable", "2030-08-01", "2030-08-02", 1, codes.Internal, false)
	count, err := db.Collection("reservation").CountDocuments(ctx, bson.M{})
	if err != nil || count != 2 {
		t.Fatalf("persisted bookings=%d err=%v; want 2", count, err)
	}
}
