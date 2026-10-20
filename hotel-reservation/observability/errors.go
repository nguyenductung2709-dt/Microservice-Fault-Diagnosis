package observability

import (
	"context"
	"errors"
	"net"
	"syscall"

	"github.com/bradfitz/gomemcache/memcache"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	otelcodes "go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// ErrorType provides a small, stable vocabulary for errors across services.
func ErrorType(err error) string {
	if err == nil {
		return ""
	}
	if errors.Is(err, context.DeadlineExceeded) || mongo.IsTimeout(err) {
		return "timeout"
	}
	if errors.Is(err, context.Canceled) {
		return "canceled"
	}
	var networkError net.Error
	if errors.As(err, &networkError) && networkError.Timeout() {
		return "timeout"
	}
	// Socket errors are commonly wrapped by net.OpError and os.SyscallError.
	// Connection refusal means the dependency is unavailable, not an application bug.
	if errors.Is(err, syscall.ECONNREFUSED) {
		return "unavailable"
	}
	if errors.Is(err, memcache.ErrCacheMiss) {
		return "cache_miss"
	}
	if errors.Is(err, mongo.ErrNoDocuments) {
		return "not_found"
	}
	if mongo.IsDuplicateKeyError(err) {
		return "conflict"
	}
	switch status.Code(err) {
	case codes.DeadlineExceeded:
		return "timeout"
	case codes.Canceled:
		return "canceled"
	case codes.Unavailable:
		return "unavailable"
	case codes.InvalidArgument, codes.OutOfRange:
		return "invalid_argument"
	case codes.Unauthenticated:
		return "unauthenticated"
	case codes.PermissionDenied:
		return "permission_denied"
	case codes.NotFound:
		return "not_found"
	case codes.AlreadyExists, codes.Aborted, codes.FailedPrecondition:
		return "conflict"
	case codes.ResourceExhausted:
		return "resource_exhausted"
	default:
		return "internal"
	}
}

func RecordError(span trace.Span, err error) {
	if err == nil {
		return
	}
	if errors.Is(err, memcache.ErrCacheMiss) {
		span.SetAttributes(attribute.Bool("cache.hit", false))
		return
	}
	if errors.Is(err, mongo.ErrNoDocuments) {
		span.SetAttributes(attribute.Int("db.response.returned_rows", 0))
		return
	}
	span.SetAttributes(attribute.String("error.type", ErrorType(err)))
	span.RecordError(err)
	span.SetStatus(otelcodes.Error, "dependency operation failed")
}

// StartDependency records safe dependency metadata without queries or payloads.
func StartDependency(ctx context.Context, operation, system, address string) (context.Context, trace.Span) {
	return otel.Tracer(Scope).Start(ctx, operation, trace.WithSpanKind(trace.SpanKindClient), trace.WithAttributes(
		attribute.String("db.system.name", system), attribute.String("server.address", address), attribute.String("dependency.name", address),
	))
}
