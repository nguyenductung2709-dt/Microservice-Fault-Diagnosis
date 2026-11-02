package user

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"net"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/user/proto"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	"github.com/google/uuid"
	"github.com/rs/zerolog"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/keepalive"
	"google.golang.org/grpc/status"
)

const name = "srv-user"

// Server implements the user service
type Server struct {
	pb.UnimplementedUserServer

	users map[string]string
	uuid  string

	TracerProvider trace.TracerProvider
	Registry       *registry.Client
	Port           int
	IpAddr         string
	MongoClient    *mongo.Client
}

// Run starts the server
func (s *Server) Run(ctx context.Context) error {
	if s.Port == 0 {
		return fmt.Errorf("server port must be set")
	}

	if s.users == nil {
		users, err := loadUsers(ctx, s.MongoClient.Database("user-db").Collection("user"))
		if err != nil {
			return fmt.Errorf("load user data: %w", err)
		}
		s.users = users
	}

	s.uuid = uuid.New().String()

	opts := []grpc.ServerOption{
		grpc.KeepaliveParams(keepalive.ServerParameters{
			Timeout: 120 * time.Second,
		}),
		grpc.KeepaliveEnforcementPolicy(keepalive.EnforcementPolicy{
			PermitWithoutStream: true,
		}),
		observability.GRPCServerOption(s.TracerProvider),
	}

	if tlsopt := tls.GetServerOpt(); tlsopt != nil {
		opts = append(opts, tlsopt)
	}

	srv := grpc.NewServer(opts...)

	pb.RegisterUserServer(srv, s)

	lis, err := net.Listen("tcp", fmt.Sprintf(":%d", s.Port))
	if err != nil {
		return fmt.Errorf("listen for user RPCs: %w", err)
	}

	defer func() {
		if err := lis.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			logger := observability.Logger(ctx)
			logger.Error().Err(err).Msg("Could not close user listener")
		}
	}()

	err = s.Registry.Register(name, s.uuid, s.IpAddr, s.Port)
	if err != nil {
		return fmt.Errorf("failed register: %v", err)
	}
	logger := observability.Logger(ctx)
	logger.Info().Str("event", "service.registered").Str("dependency.name", "consul").Int("server.port", s.Port).Msg("User service registered")

	defer s.Shutdown()
	return observability.ServeGRPC(ctx, srv, lis)
}

// Shutdown cleans up any processes
func (s *Server) Shutdown() {
	if err := s.Registry.Deregister(s.uuid); err != nil {
		logger := observability.Logger(context.Background())
		logger.Error().Err(err).Str("dependency.name", "consul").Msg("Could not deregister user service")
	}
}

// CheckUser returns whether the username and password are correct.
func (s *Server) CheckUser(ctx context.Context, req *pb.Request) (result *pb.Result, err error) {
	started := time.Now()
	defer func() {
		level, event, outcome := zerolog.WarnLevel, "authentication.rejected", "rejected"
		if err != nil {
			level, event, outcome = zerolog.ErrorLevel, "authentication.failed", "error"
			switch status.Code(err) {
			case codes.Canceled:
				level, outcome = zerolog.InfoLevel, "canceled"
			case codes.InvalidArgument:
				level, outcome = zerolog.WarnLevel, "rejected"
			}
		} else if result != nil && result.Correct {
			level, event, outcome = zerolog.InfoLevel, "authentication.accepted", "success"
		}
		logger := observability.Logger(ctx)
		entry := logger.WithLevel(level).Str("event", event).Str("operation", "check_user").Str("outcome", outcome).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond))
		if err != nil {
			entry.Str("error.type", observability.ErrorType(err))
		}
		entry.Msg("Authentication outcome")
	}()
	if err := ctx.Err(); err != nil {
		return nil, status.FromContextError(err).Err()
	}
	if req == nil {
		return nil, status.Error(codes.InvalidArgument, "authentication request is required")
	}
	if s.users == nil {
		return nil, status.Error(codes.Unavailable, "user data is not initialized")
	}

	sum := sha256.Sum256([]byte(req.Password))
	pass := fmt.Sprintf("%x", sum)
	stored, found := s.users[req.Username]
	return &pb.Result{Correct: found && pass == stored}, nil
}

// loadUsers loads credentials once at startup; request authentication uses the
// in-memory map. Failed loads must not publish partially decoded credentials.
func loadUsers(ctx context.Context, collection *mongo.Collection) (result map[string]string, err error) {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	ctx, span := observability.StartDependency(ctx, "mongodb_user_load", "mongodb", "mongodb-user")
	started := time.Now()
	defer func() {
		defer span.End()
		observability.RecordError(span, err)
		logger := observability.Logger(ctx)
		if err != nil {
			level, outcome := zerolog.ErrorLevel, "error"
			if ctx.Err() == context.Canceled {
				level, outcome = zerolog.InfoLevel, "canceled"
			}
			logger.WithLevel(level).Str("event", "dependency.failed").Str("operation", "mongodb_user_load").
				Str("dependency.name", "mongodb-user").Str("db.system.name", "mongodb").Str("outcome", outcome).
				Str("error.type", observability.ErrorType(err)).
				Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not load user data")
			return
		}
		logger.Info().Str("event", "user.data.loaded").Str("operation", "mongodb_user_load").Str("dependency.name", "mongodb-user").
			Str("outcome", "success").Int("loaded_record_count", len(result)).
			Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("User data loaded")
	}()
	cursor, err := collection.Find(ctx, bson.D{})
	if err != nil {
		return nil, err
	}
	// Cursor.All closes the cursor, including on failure.
	var users []User
	if err = cursor.All(ctx, &users); err != nil {
		return nil, err
	}
	result = make(map[string]string, len(users))
	for _, user := range users {
		result[user.Username] = user.Password
	}
	return result, nil
}

type User struct {
	Username string `bson:"username"`
	Password string `bson:"password"`
}
