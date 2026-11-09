package observability

import (
	"context"
	"errors"
	"go.opentelemetry.io/otel/metric"
	"net"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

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
	ctx, span := otel.Tracer(Scope).Start(ctx, operation, trace.WithSpanKind(trace.SpanKindClient), trace.WithAttributes(
		attribute.String("db.system.name", system), attribute.String("server.address", address), attribute.String("dependency.name", address),
	))
	metrics := activeRequestMetrics.Load()
	if metrics == nil {
		return ctx, span
	}
	fullMethod, _ := ctx.Value(rpcMethodKey{}).(string)
	service, method, _ := strings.Cut(strings.TrimPrefix(fullMethod, "/"), "/")
	measured := &dependencySpan{Span: span, metrics: metrics, started: time.Now(), attrs: []attribute.KeyValue{
		attribute.String("dependency.name", address), attribute.String("dependency.operation", operation),
		attribute.String("db.system.name", system), attribute.String("parent.rpc.service", service),
		attribute.String("parent.rpc.method", method),
	}}
	return trace.ContextWithSpan(ctx, measured), measured
}

// Record even unsampled spans. The metric measures all completed operations,
// with the same parent RPC scope as the denominator request counter.
type dependencySpan struct {
	trace.Span
	metrics *RequestMetrics
	started time.Time
	attrs   []attribute.KeyValue
	failed  atomic.Bool
	ended   sync.Once
}

func (s *dependencySpan) SetStatus(code otelcodes.Code, description string) {
	if code == otelcodes.Error {
		s.failed.Store(true)
	}
	s.Span.SetStatus(code, description)
}

func (s *dependencySpan) End(options ...trace.SpanEndOption) {
	s.ended.Do(func() {
		outcome := "success"
		if s.failed.Load() {
			outcome = "error"
		}
		attrs := append(append([]attribute.KeyValue{}, s.attrs...), attribute.String("outcome", outcome))
		// Metrics must not depend on trace sampling or a canceled request context.
		s.metrics.dependencyDuration.Record(context.Background(), time.Since(s.started).Seconds(), metric.WithAttributes(attrs...))
		s.Span.End(options...)
	})
}
