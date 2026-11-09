package observability

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"go.opentelemetry.io/otel/attribute"
	otelprom "go.opentelemetry.io/otel/exporters/prometheus"
	"go.opentelemetry.io/otel/metric"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/resource"
)

// RequestMetrics records bounded-cardinality server request measurements.
type RequestMetrics struct {
	httpRequests       metric.Int64Counter
	grpcRequests       metric.Int64Counter
	dependencyDuration metric.Float64Histogram
}

var activeRequestMetrics atomic.Pointer[RequestMetrics]

func serveMetrics(runtime *Runtime) (func(), error) {
	address := os.Getenv("METRICS_LISTEN_ADDRESS")
	if address == "" {
		address = ":9464"
	}
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return nil, err
	}
	server := &http.Server{Handler: runtime.MetricsHandler, ReadHeaderTimeout: 5 * time.Second}
	finished := make(chan error, 1)
	go func() { finished <- server.Serve(listener) }()
	return func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := server.Shutdown(ctx); err != nil {
			_ = server.Close()
			runtime.Logger.Error().Err(err).Str("event", "metrics.server.shutdown.failed").Str("error.type", "internal").Msg("Could not stop metrics endpoint cleanly")
		}
		if err := <-finished; err != nil && !errors.Is(err, http.ErrServerClosed) {
			runtime.Logger.Error().Err(err).Str("event", "metrics.server.failed").Str("error.type", "internal").Msg("Metrics endpoint stopped unexpectedly")
		}
	}, nil
}

func newMetrics(res *resource.Resource) (*sdkmetric.MeterProvider, http.Handler, *RequestMetrics, error) {
	registry := prometheus.NewRegistry()
	identity := prometheus.Labels{}
	for _, key := range []attribute.Key{"service.name", "service.version", "deployment.environment.name"} {
		if value, ok := res.Set().Value(key); ok {
			identity[strings.ReplaceAll(string(key), ".", "_")] = value.AsString()
		}
	}
	registerer := prometheus.WrapRegistererWith(identity, registry)
	for _, collector := range []prometheus.Collector{
		collectors.NewGoCollector(),
		collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}),
		newCgroupCollector("/proc/self/cgroup", "/sys/fs/cgroup"),
	} {
		if err := registerer.Register(collector); err != nil {
			return nil, nil, nil, fmt.Errorf("register runtime metrics: %w", err)
		}
	}
	exporter, err := otelprom.New(
		otelprom.WithRegisterer(registry),
		otelprom.WithoutTargetInfo(),
		otelprom.WithoutScopeInfo(),
		otelprom.WithResourceAsConstantLabels(attribute.NewAllowKeysFilter(
			attribute.Key("service.name"),
			attribute.Key("service.version"),
			attribute.Key("deployment.environment.name"),
		)),
	)
	if err != nil {
		return nil, nil, nil, err
	}
	provider := sdkmetric.NewMeterProvider(sdkmetric.WithReader(exporter), sdkmetric.WithResource(res))
	meter := provider.Meter(Scope)
	m := &RequestMetrics{}
	if m.httpRequests, err = meter.Int64Counter("http.server.request.count", metric.WithUnit("{request}"), metric.WithDescription("Number of completed HTTP server requests")); err != nil {
		return nil, nil, nil, err
	}
	if m.grpcRequests, err = meter.Int64Counter("rpc.server.call.count", metric.WithUnit("{call}"), metric.WithDescription("Number of completed gRPC server calls")); err != nil {
		return nil, nil, nil, err
	}
	if m.dependencyDuration, err = meter.Float64Histogram("dependency.operation.duration",
		metric.WithUnit("s"), metric.WithDescription("Completed dependency operation duration; count includes each attempted operation"),
		metric.WithExplicitBucketBoundaries(.0001, .0005, .001, .005, .01, .025, .05, .1, .25, .5, 1, 5)); err != nil {
		return nil, nil, nil, err
	}
	return provider, promhttp.HandlerFor(registry, promhttp.HandlerOpts{}), m, nil
}

func recordHTTP(ctx context.Context, method, route, outcome string, status int, errorType string) {
	m := activeRequestMetrics.Load()
	if m == nil {
		return
	}
	attrs := []attribute.KeyValue{
		attribute.String("http.request.method", method),
		attribute.String("http.route", route),
		attribute.String("outcome", outcome),
	}
	if status > 0 {
		attrs = append(attrs, attribute.Int("http.response.status_code", status))
	}
	if errorType != "" {
		attrs = append(attrs, attribute.String("error.type", errorType))
	}
	options := metric.WithAttributes(attrs...)
	m.httpRequests.Add(ctx, 1, options)
}

func recordGRPC(ctx context.Context, service, method string, code int, outcome, errorType string) {
	m := activeRequestMetrics.Load()
	if m == nil {
		return
	}
	attrs := []attribute.KeyValue{
		attribute.String("rpc.system", "grpc"),
		attribute.String("rpc.service", service),
		attribute.String("rpc.method", method),
		attribute.Int("rpc.grpc.status_code", code),
		attribute.String("outcome", outcome),
	}
	if errorType != "" {
		attrs = append(attrs, attribute.String("error.type", errorType))
	}
	options := metric.WithAttributes(attrs...)
	m.grpcRequests.Add(ctx, 1, options)
}
