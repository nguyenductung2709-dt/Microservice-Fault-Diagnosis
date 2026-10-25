package frontend

import (
	"context"
	"strings"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/rs/zerolog"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/stats"
	"google.golang.org/grpc/status"
)

// Install after OTel's handler: gRPC chains TagRPC contexts, so these logs use
// the actual outbound RPC span, without adding another span around the call.
func withDependencyLogging(name string) dialer.DialOption {
	return func(string) (grpc.DialOption, error) {
		return grpc.WithStatsHandler(dependencyLogHandler{dependency: strings.TrimPrefix(name, "srv-")}), nil
	}
}

type dependencyLogHandler struct{ dependency string }
type methodKey struct{}

func (h dependencyLogHandler) TagRPC(ctx context.Context, info *stats.RPCTagInfo) context.Context {
	return context.WithValue(ctx, methodKey{}, info.FullMethodName)
}
func (dependencyLogHandler) TagConn(ctx context.Context, _ *stats.ConnTagInfo) context.Context {
	return ctx
}
func (dependencyLogHandler) HandleConn(context.Context, stats.ConnStats) {}
func (h dependencyLogHandler) HandleRPC(ctx context.Context, event stats.RPCStats) {
	end, ok := event.(*stats.End)
	if !ok || end.Error == nil {
		return
	}
	level, outcome := zerolog.ErrorLevel, "error"
	switch status.Code(end.Error) {
	case codes.Canceled:
		level, outcome = zerolog.InfoLevel, "canceled"
	case codes.InvalidArgument, codes.NotFound, codes.PermissionDenied, codes.Unauthenticated,
		codes.AlreadyExists, codes.FailedPrecondition, codes.Aborted, codes.OutOfRange:
		level, outcome = zerolog.WarnLevel, "rejected"
	}
	method, _ := ctx.Value(methodKey{}).(string)
	logger := observability.Logger(ctx)
	logger.WithLevel(level).Str("event", "dependency.failed").Str("dependency.name", h.dependency).
		Str("operation", method).Str("outcome", outcome).Str("rpc.system", "grpc").Int("rpc.grpc.status_code", int(status.Code(end.Error))).
		Str("error.type", observability.ErrorType(end.Error)).
		Float64("duration_ms", float64(end.EndTime.Sub(end.BeginTime))/float64(time.Millisecond)).
		Msg("Frontend downstream RPC failed")
}
