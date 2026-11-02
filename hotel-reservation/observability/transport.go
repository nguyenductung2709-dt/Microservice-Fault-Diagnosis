package observability

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/felixge/httpsnoop"
	"github.com/rs/zerolog"
	"go.opentelemetry.io/contrib/instrumentation/google.golang.org/grpc/otelgrpc"
	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/stats"
	"google.golang.org/grpc/status"
)

func tracerProvider(provider trace.TracerProvider) trace.TracerProvider {
	if provider != nil {
		return provider
	}
	return otel.GetTracerProvider()
}

type originalURLKey struct{}

// HTTPHandler names spans by route and strips the query string from telemetry.
// The application still receives the complete request, including query values.
func HTTPHandler(provider trace.TracerProvider, route string, handler http.Handler) http.Handler {
	restore := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("http.route", route))
		request := r.Clone(r.Context())
		if original, ok := r.Context().Value(originalURLKey{}).(*url.URL); ok {
			request.URL = original
		}
		started := time.Now()
		var metrics httpsnoop.Metrics
		completed := false
		defer func() {
			level, outcome, errorType := zerolog.InfoLevel, "success", ""
			switch {
			case !completed:
				level, outcome, errorType = zerolog.ErrorLevel, "error", "internal"
			case metrics.Code >= 500:
				level, outcome, errorType = zerolog.ErrorLevel, "error", httpErrorType(metrics.Code)
			case metrics.Code >= 400:
				level, outcome, errorType = zerolog.WarnLevel, "rejected", httpErrorType(metrics.Code)
			}
			if errorType != "" {
				trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("error.type", errorType))
			}
			statusCode := 0
			if completed {
				statusCode = metrics.Code
			}
			duration := time.Since(started)
			recordHTTP(r.Context(), r.Method, route, outcome, statusCode, errorType)
			logger := Logger(r.Context())
			event := logger.WithLevel(level).Str("event", "http.request.completed").
				Str("operation", r.Method+" "+route).Str("http.request.method", r.Method).
				Str("http.route", route).Float64("duration_ms", float64(duration)/float64(time.Millisecond)).
				Str("outcome", outcome)
			if completed {
				event.Int("http.response.status_code", metrics.Code)
			} else {
				// Preserve net/http's panic handling, and do not invent a response status.
				event.Bool("handler.aborted", true)
			}
			if errorType != "" {
				event.Str("error.type", errorType)
			}
			event.Msg("HTTP request completed")
		}()
		metrics = httpsnoop.CaptureMetrics(handler, w, request)
		completed = true
	})
	instrumented := otelhttp.NewHandler(restore, route,
		otelhttp.WithTracerProvider(tracerProvider(provider)), otelhttp.WithPropagators(propagators()),
		otelhttp.WithSpanNameFormatter(func(_ string, r *http.Request) string { return "HTTP " + r.Method + " " + route }),
	)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		safe := r.Clone(context.WithValue(r.Context(), originalURLKey{}, r.URL))
		copied := *r.URL
		copied.RawQuery = ""
		copied.ForceQuery = false
		copied.User = nil
		safe.URL = &copied
		instrumented.ServeHTTP(w, safe)
	})
}

type classifiedStatsHandler struct {
	stats.Handler
	server bool
}

type rpcMethodKey struct{}

func (h classifiedStatsHandler) TagRPC(ctx context.Context, info *stats.RPCTagInfo) context.Context {
	ctx = h.Handler.TagRPC(ctx, info)
	if h.server {
		ctx = context.WithValue(ctx, rpcMethodKey{}, info.FullMethodName)
	}
	return ctx
}

func (h classifiedStatsHandler) HandleRPC(ctx context.Context, event stats.RPCStats) {
	if end, ok := event.(*stats.End); ok {
		if end.Error != nil {
			trace.SpanFromContext(ctx).SetAttributes(attribute.String("error.type", ErrorType(end.Error)))
		}
		if h.server {
			logRPCCompletion(ctx, end)
		}
	}
	h.Handler.HandleRPC(ctx, event)
}

func GRPCServerOption(provider trace.TracerProvider) grpc.ServerOption {
	return grpc.StatsHandler(classifiedStatsHandler{Handler: otelgrpc.NewServerHandler(otelgrpc.WithTracerProvider(tracerProvider(provider)), otelgrpc.WithPropagators(propagators())), server: true})
}

func GRPCClientOption(provider trace.TracerProvider) grpc.DialOption {
	return grpc.WithStatsHandler(classifiedStatsHandler{Handler: otelgrpc.NewClientHandler(otelgrpc.WithTracerProvider(tracerProvider(provider)), otelgrpc.WithPropagators(propagators()))})
}

// Stats End covers unary and streaming RPCs. Log before the OTel handler ends
// the server span, and never include status messages, metadata or RPC payloads.
func logRPCCompletion(ctx context.Context, end *stats.End) {
	code := status.Code(end.Error)
	if errors.Is(end.Error, context.Canceled) || errors.Is(end.Error, context.DeadlineExceeded) {
		code = status.FromContextError(end.Error).Code()
	}
	level, outcome := zerolog.InfoLevel, "success"
	switch code {
	case codes.OK:
	case codes.Canceled:
		outcome = "canceled"
	case codes.InvalidArgument, codes.NotFound, codes.AlreadyExists, codes.PermissionDenied,
		codes.Unauthenticated, codes.FailedPrecondition, codes.Aborted, codes.OutOfRange:
		level, outcome = zerolog.WarnLevel, "rejected"
	default:
		level, outcome = zerolog.ErrorLevel, "error"
	}
	fullMethod, _ := ctx.Value(rpcMethodKey{}).(string)
	service, method, _ := strings.Cut(strings.TrimPrefix(fullMethod, "/"), "/")
	logger := Logger(ctx)
	event := logger.WithLevel(level).Str("event", "rpc.server.completed").Str("operation", fullMethod).
		Str("rpc.system", "grpc").Str("rpc.service", service).Str("rpc.method", method).
		Int("rpc.grpc.status_code", int(code)).Str("outcome", outcome).
		Float64("duration_ms", float64(end.EndTime.Sub(end.BeginTime))/float64(time.Millisecond))
	if end.Error != nil {
		event.Str("error.type", ErrorType(end.Error))
	}
	errorType := ""
	if end.Error != nil {
		errorType = ErrorType(end.Error)
	}
	recordGRPC(ctx, service, method, int(code), outcome, errorType)
	event.Msg("RPC request completed")
}

func ServeGRPC(ctx context.Context, server *grpc.Server, listener net.Listener) error {
	finished := make(chan struct{})
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		select {
		case <-ctx.Done():
			drained := make(chan struct{})
			go func() { server.GracefulStop(); close(drained) }()
			timer := time.NewTimer(5 * time.Second)
			defer timer.Stop()
			select {
			case <-drained:
			case <-timer.C:
				server.Stop()
				<-drained
			}
		case <-finished:
		}
	}()
	err := server.Serve(listener)
	close(finished)
	<-stopped
	if ctx.Err() != nil || errors.Is(err, grpc.ErrServerStopped) {
		return nil
	}
	return err
}

func ServeHTTP(ctx context.Context, server *http.Server, tls bool) error {
	finished := make(chan struct{})
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		select {
		case <-ctx.Done():
			shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := server.Shutdown(shutdownCtx); err != nil {
				if err := server.Close(); err != nil {
					logger := Logger(ctx)
					logger.Error().Str("error.type", ErrorType(err)).Msg("Could not close HTTP server")
				}
			}
		case <-finished:
		}
	}()
	var err error
	if tls {
		err = server.ListenAndServeTLS("x509/server_cert.pem", "x509/server_key.pem")
	} else {
		err = server.ListenAndServe()
	}
	close(finished)
	<-stopped
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

func httpErrorType(code int) string {
	switch code {
	case http.StatusBadRequest, http.StatusUnprocessableEntity:
		return "invalid_argument"
	case http.StatusUnauthorized:
		return "unauthenticated"
	case http.StatusForbidden:
		return "permission_denied"
	case http.StatusNotFound:
		return "not_found"
	case http.StatusConflict:
		return "conflict"
	case http.StatusTooManyRequests:
		return "resource_exhausted"
	case http.StatusRequestTimeout, http.StatusGatewayTimeout:
		return "timeout"
	case http.StatusBadGateway, http.StatusServiceUnavailable:
		return "unavailable"
	default:
		return "internal"
	}
}
