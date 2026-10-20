// Package observability defines the telemetry contract shared by every service.
package observability

import (
	"context"
	"fmt"
	"io"
	"math"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/google/uuid"
	"github.com/rs/zerolog"
	"github.com/rs/zerolog/log"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

const Scope = "hotel-reservation/observability"

// Version can be set at build time with -ldflags=-X; SERVICE_VERSION overrides it.
var Version = "dev"

type Runtime struct {
	TracerProvider *sdktrace.TracerProvider
	Resource       *resource.Resource
	Logger         zerolog.Logger
}

// Init configures native OpenTelemetry. Export uses OTLP HTTP/protobuf; the
// standard OTEL_EXPORTER_OTLP[_TRACES]_* variables configure the destination.
// Export is asynchronous and a missing collector does not prevent startup.
func Init(ctx context.Context, service string) (*Runtime, error) {
	protocol := os.Getenv("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL")
	if protocol == "" {
		protocol = os.Getenv("OTEL_EXPORTER_OTLP_PROTOCOL")
	}
	if protocol != "" && protocol != "http/protobuf" {
		return nil, fmt.Errorf("OTLP trace protocol must be http/protobuf")
	}

	sampler, err := samplerFromEnv()
	if err != nil {
		return nil, err
	}
	res, err := serviceResource(ctx, service)
	if err != nil {
		return nil, err
	}
	opts := []sdktrace.TracerProviderOption{sdktrace.WithResource(res), sdktrace.WithSampler(sampler)}
	exporter := os.Getenv("OTEL_TRACES_EXPORTER")
	if exporter != "" && exporter != "otlp" && exporter != "none" {
		return nil, fmt.Errorf("OTEL_TRACES_EXPORTER must be otlp or none")
	}
	if exporter != "none" && !strings.EqualFold(os.Getenv("OTEL_SDK_DISABLED"), "true") {
		exp, err := otlptracehttp.New(ctx, otlptracehttp.WithTimeout(3*time.Second))
		if err != nil {
			return nil, fmt.Errorf("initialize OTLP trace exporter: %w", err)
		}
		opts = append(opts, sdktrace.WithBatcher(exp, sdktrace.WithBatchTimeout(time.Second)))
	} else {
		opts = append(opts, sdktrace.WithSampler(sdktrace.NeverSample()))
	}
	provider := sdktrace.NewTracerProvider(opts...)
	runtime := &Runtime{TracerProvider: provider, Resource: res, Logger: NewLogger(os.Stdout, res)}
	otel.SetTracerProvider(provider)
	otel.SetTextMapPropagator(propagators())
	otel.SetErrorHandler(otel.ErrorHandlerFunc(func(err error) {
		runtime.Logger.Error().Err(err).Str("error.type", "telemetry_export").Msg("Telemetry export failed")
	}))
	return runtime, nil
}

func serviceResource(ctx context.Context, service string) (*resource.Resource, error) {
	if override := os.Getenv("OTEL_SERVICE_NAME"); override != "" {
		service = override
	}
	if strings.TrimSpace(service) == "" {
		return nil, fmt.Errorf("service name is required")
	}
	version := os.Getenv("SERVICE_VERSION")
	if version == "" {
		version = Version
	}
	environment := os.Getenv("DEPLOYMENT_ENVIRONMENT")
	if environment == "" {
		environment = "local"
	}
	host, _ := os.Hostname()
	defaults := resource.NewSchemaless(
		attribute.String("host.name", host),
		attribute.String("service.name", service), attribute.String("service.namespace", "hotel-reservation"),
		attribute.String("service.version", version), attribute.String("service.instance.id", uuid.NewString()),
		attribute.String("deployment.environment.name", environment),
	)
	// Explicit OTEL_RESOURCE_ATTRIBUTES may override defaults for deployment metadata.
	configured, err := resource.New(ctx, resource.WithFromEnv(), resource.WithTelemetrySDK())
	if err != nil {
		return nil, fmt.Errorf("configure telemetry resource: %w", err)
	}
	merged, err := resource.Merge(defaults, configured)
	if err != nil {
		return nil, err
	}
	// WithFromEnv supplies unknown_service when no OTEL_SERVICE_NAME is present.
	return resource.Merge(merged, resource.NewSchemaless(attribute.String("service.name", service)))
}

func samplerFromEnv() (sdktrace.Sampler, error) {
	name := os.Getenv("OTEL_TRACES_SAMPLER")
	if name == "" {
		name = "parentbased_traceidratio"
	}
	switch name {
	case "always_on":
		return sdktrace.AlwaysSample(), nil
	case "always_off":
		return sdktrace.NeverSample(), nil
	case "parentbased_always_on":
		return sdktrace.ParentBased(sdktrace.AlwaysSample()), nil
	case "parentbased_always_off":
		return sdktrace.ParentBased(sdktrace.NeverSample()), nil
	case "traceidratio", "parentbased_traceidratio":
		ratio := 0.01
		if value := os.Getenv("OTEL_TRACES_SAMPLER_ARG"); value != "" {
			var err error
			ratio, err = strconv.ParseFloat(value, 64)
			if err != nil || math.IsNaN(ratio) || math.IsInf(ratio, 0) || ratio < 0 || ratio > 1 {
				return nil, fmt.Errorf("OTEL_TRACES_SAMPLER_ARG must be a number between 0 and 1")
			}
		}
		sampler := sdktrace.TraceIDRatioBased(ratio)
		if name == "parentbased_traceidratio" {
			return sdktrace.ParentBased(sampler), nil
		}
		return sampler, nil
	default:
		return nil, fmt.Errorf("unsupported OTEL_TRACES_SAMPLER %q", name)
	}
}

func propagators() propagation.TextMapPropagator {
	return propagation.NewCompositeTextMapPropagator(propagation.TraceContext{}, propagation.Baggage{})
}

// NewLogger puts the same service identity on logs and traces. JSON log
// collection and application-wide event instrumentation are separate work.
func NewLogger(out io.Writer, res *resource.Resource) zerolog.Logger {
	writer := zerolog.ConsoleWriter{Out: out, TimeFormat: time.RFC3339Nano}
	context := zerolog.New(writer).With().Timestamp()
	for _, key := range []string{"service.name", "service.namespace", "service.version", "service.instance.id", "deployment.environment.name", "host.name"} {
		if value, ok := res.Set().Value(attribute.Key(key)); ok {
			context = context.Str(key, value.AsString())
		}
	}
	return context.Logger()
}

// Logger is the common entry point for request-aware logs in subsequent work.
func Logger(ctx context.Context) zerolog.Logger {
	logger := log.Logger.With()
	sc := trace.SpanContextFromContext(ctx)
	if sc.IsValid() {
		logger = logger.Str("trace_id", sc.TraceID().String()).Str("span_id", sc.SpanID().String())
	}
	return logger.Logger()
}

// Run establishes lifecycle handling once for all service executables.
func Run(service string, serve func(context.Context, *Runtime) error) (err error) {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	runtime, err := Init(ctx, service)
	if err != nil {
		return err
	}
	zerolog.TimestampFunc = func() time.Time { return time.Now().UTC() }
	log.Logger = runtime.Logger
	defer func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if shutdownErr := runtime.TracerProvider.Shutdown(shutdownCtx); shutdownErr != nil {
			runtime.Logger.Error().Err(shutdownErr).Str("error.type", "telemetry_shutdown").Msg("Could not flush telemetry")
		}
	}()
	return serve(ctx, runtime)
}
