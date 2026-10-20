package observability

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/url"
	"time"

	"github.com/felixge/httpsnoop"
	"go.opentelemetry.io/contrib/instrumentation/google.golang.org/grpc/otelgrpc"
	"go.opentelemetry.io/contrib/instrumentation/net/http/otelhttp"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/stats"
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
		metrics := httpsnoop.CaptureMetrics(handler, w, request)
		if metrics.Code >= 400 {
			trace.SpanFromContext(r.Context()).SetAttributes(attribute.String("error.type", httpErrorType(metrics.Code)))
		}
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

type classifiedStatsHandler struct{ stats.Handler }

func (h classifiedStatsHandler) HandleRPC(ctx context.Context, event stats.RPCStats) {
	if end, ok := event.(*stats.End); ok && end.Error != nil {
		trace.SpanFromContext(ctx).SetAttributes(attribute.String("error.type", ErrorType(end.Error)))
	}
	h.Handler.HandleRPC(ctx, event)
}

func GRPCServerOption(provider trace.TracerProvider) grpc.ServerOption {
	return grpc.StatsHandler(classifiedStatsHandler{otelgrpc.NewServerHandler(otelgrpc.WithTracerProvider(tracerProvider(provider)), otelgrpc.WithPropagators(propagators()))})
}

func GRPCClientOption(provider trace.TracerProvider) grpc.DialOption {
	return grpc.WithStatsHandler(classifiedStatsHandler{otelgrpc.NewClientHandler(otelgrpc.WithTracerProvider(tracerProvider(provider)), otelgrpc.WithPropagators(propagators()))})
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
				server.Close()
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
