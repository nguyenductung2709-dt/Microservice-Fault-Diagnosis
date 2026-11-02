package observability

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	otelcodes "go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
	collector "go.opentelemetry.io/proto/otlp/collector/trace/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	health "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
)

func attributes(values []attribute.KeyValue) map[string]string {
	result := map[string]string{}
	for _, a := range values {
		result[string(a.Key)] = a.Value.Emit()
	}
	return result
}

func TestResourceIdentity(t *testing.T) {
	t.Setenv("OTEL_SERVICE_NAME", "")
	t.Setenv("SERVICE_VERSION", "test-build")
	t.Setenv("DEPLOYMENT_ENVIRONMENT", "test")
	t.Setenv("OTEL_RESOURCE_ATTRIBUTES", "service.instance.id=test-instance,service.namespace=test-hotels")
	res, err := serviceResource(context.Background(), "rate")
	if err != nil {
		t.Fatal(err)
	}
	attrs := attributes(res.Attributes())
	for key, want := range map[string]string{"service.name": "rate", "service.version": "test-build", "service.instance.id": "test-instance", "service.namespace": "test-hotels", "deployment.environment.name": "test"} {
		if attrs[key] != want {
			t.Errorf("%s=%q want %q", key, attrs[key], want)
		}
	}
	t.Setenv("OTEL_RESOURCE_ATTRIBUTES", "")
	first, _ := serviceResource(context.Background(), "rate")
	second, _ := serviceResource(context.Background(), "rate")
	if attributes(first.Attributes())["service.instance.id"] == attributes(second.Attributes())["service.instance.id"] {
		t.Fatal("separate service instances must have distinct IDs")
	}
}

func TestSamplingValidationAndParentDecisions(t *testing.T) {
	t.Setenv("OTEL_TRACES_SAMPLER", "parentbased_traceidratio")
	for _, value := range []string{"-1", "1.1", "NaN", "Inf", "invalid"} {
		t.Setenv("OTEL_TRACES_SAMPLER_ARG", value)
		if _, err := samplerFromEnv(); err == nil {
			t.Fatalf("accepted invalid ratio %q", value)
		}
	}
	t.Setenv("OTEL_TRACES_SAMPLER_ARG", "0")
	sampler, err := samplerFromEnv()
	if err != nil {
		t.Fatal(err)
	}
	provider := sdktrace.NewTracerProvider(sdktrace.WithSampler(sampler))
	defer func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	id, _ := trace.TraceIDFromHex("0123456789abcdef0123456789abcdef")
	parentID, _ := trace.SpanIDFromHex("0123456789abcdef")
	for _, sampled := range []bool{true, false} {
		flags := trace.TraceFlags(0)
		if sampled {
			flags = trace.FlagsSampled
		}
		ctx := trace.ContextWithRemoteSpanContext(context.Background(), trace.NewSpanContext(trace.SpanContextConfig{TraceID: id, SpanID: parentID, Remote: true, TraceFlags: flags}))
		_, span := provider.Tracer(Scope).Start(ctx, "child")
		if span.SpanContext().IsSampled() != sampled {
			t.Error("did not preserve parent sampling decision")
		}
		span.End()
	}
}

func TestHTTPPreservesRequestButRedactsTelemetry(t *testing.T) {
	exporter := tracetest.NewInMemoryExporter()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
	defer func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	handler := HTTPHandler(provider, "/user", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("password") != "query-secret" {
			t.Error("handler lost original query")
		}
		body, _ := io.ReadAll(r.Body)
		if string(body) != "body-secret" {
			t.Error("handler lost original body")
		}
		http.Error(w, "response-secret", http.StatusUnauthorized)
	}))
	req := httptest.NewRequest(http.MethodPost, "http://example.test/user?password=query-secret", strings.NewReader("body-secret"))
	req.Header.Set("Authorization", "Bearer header-secret")
	handler.ServeHTTP(httptest.NewRecorder(), req)
	spans := exporter.GetSpans()
	if len(spans) != 1 {
		t.Fatalf("spans=%d", len(spans))
	}
	if spans[0].Name != "HTTP POST /user" {
		t.Fatal(spans[0].Name)
	}
	for _, a := range spans[0].Attributes {
		value := a.Value.Emit()
		for _, secret := range []string{"query-secret", "body-secret", "response-secret", "header-secret"} {
			if strings.Contains(value, secret) {
				t.Fatalf("sensitive data recorded in %s", a.Key)
			}
		}
	}
	if attributes(spans[0].Attributes)["error.type"] != "unauthenticated" {
		t.Fatal("missing HTTP error classification")
	}
}

type healthServer struct {
	health.UnimplementedHealthServer
}

func (healthServer) Check(ctx context.Context, _ *health.HealthCheckRequest) (*health.HealthCheckResponse, error) {
	_, span := trace.SpanFromContext(ctx).TracerProvider().Tracer(Scope).Start(ctx, "database query", trace.WithSpanKind(trace.SpanKindClient))
	err := status.Error(codes.DeadlineExceeded, "database timeout")
	RecordError(span, err)
	span.End()
	return nil, err
}

func TestHTTPToGRPCPropagationAndErrorClassification(t *testing.T) {
	exporter := tracetest.NewInMemoryExporter()
	frontend := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter), sdktrace.WithResource(resource.NewSchemaless(attribute.String("service.name", "frontend"))))
	backend := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter), sdktrace.WithResource(resource.NewSchemaless(attribute.String("service.name", "rate"))))
	defer func() {
		if err := frontend.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	defer func() {
		if err := backend.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(GRPCServerOption(backend))
	health.RegisterHealthServer(server, healthServer{})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- ServeGRPC(ctx, server, listener) }()
	connection, err := grpc.NewClient(listener.Addr().String(), grpc.WithTransportCredentials(insecure.NewCredentials()), GRPCClientOption(frontend))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := connection.Close(); err != nil {
			t.Error(err)
		}
	}()
	handler := HTTPHandler(frontend, "/hotels", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, err := health.NewHealthClient(connection).Check(r.Context(), &health.HealthCheckRequest{})
		if status.Code(err) != codes.DeadlineExceeded {
			t.Errorf("RPC error=%v", err)
		}
		http.Error(w, "service unavailable", http.StatusGatewayTimeout)
	}))
	req := httptest.NewRequest(http.MethodGet, "http://example.test/hotels", nil)
	req.Header.Set("traceparent", "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01")
	handler.ServeHTTP(httptest.NewRecorder(), req)
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	spans := exporter.GetSpans()
	if len(spans) != 4 {
		t.Fatalf("expected HTTP, RPC client, RPC server, dependency; got %d", len(spans))
	}
	ids := map[trace.SpanID]bool{}
	for _, span := range spans {
		ids[span.SpanContext.SpanID()] = true
		if span.SpanContext.TraceID().String() != "0123456789abcdef0123456789abcdef" {
			t.Fatal("trace context broken")
		}
		if attributes(span.Attributes)["error.type"] != "timeout" {
			t.Fatalf("missing classified error on %q: %v", span.Name, attributes(span.Attributes))
		}
	}
	for _, span := range spans {
		if span.Name == "HTTP GET /hotels" {
			if span.Parent.SpanID().String() != "0123456789abcdef" {
				t.Fatal("lost incoming W3C parent")
			}
		} else if !ids[span.Parent.SpanID()] {
			t.Fatalf("orphan span %q", span.Name)
		}
	}
}

func TestErrorVocabularyAndExpectedMisses(t *testing.T) {
	for _, tt := range []struct {
		err  error
		want string
	}{
		{nil, ""}, {fmt.Errorf("wrapped: %w", context.DeadlineExceeded), "timeout"}, {context.Canceled, "canceled"},
		{status.Error(codes.Unavailable, "offline"), "unavailable"}, {status.Error(codes.Unauthenticated, "bad password"), "unauthenticated"},
		{mongo.ErrNoDocuments, "not_found"}, {memcache.ErrCacheMiss, "cache_miss"}, {errors.New("unexpected"), "internal"},
		{syscall.ECONNREFUSED, "unavailable"},
		{fmt.Errorf("cache dial: %w", &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}), "unavailable"},
		{&net.OpError{Op: "dial", Net: "tcp", Err: syscall.ETIMEDOUT}, "timeout"},
		{&net.OpError{Op: "dial", Net: "tcp", Err: errors.New("unexpected socket error")}, "internal"},
	} {
		if got := ErrorType(tt.err); got != tt.want {
			t.Errorf("ErrorType(%v)=%s want %s", tt.err, got, tt.want)
		}
	}
	exporter := tracetest.NewInMemoryExporter()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
	defer func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	_, span := provider.Tracer(Scope).Start(context.Background(), "cache read")
	RecordError(span, memcache.ErrCacheMiss)
	span.End()
	if exporter.GetSpans()[0].Status.Code == otelcodes.Error {
		t.Error("cache miss is not a dependency failure")
	}
}

func TestOTLPExportAndShutdownFlush(t *testing.T) {
	received := make(chan *collector.ExportTraceServiceRequest, 1)
	collectorServer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/traces" {
			t.Errorf("OTLP path=%s", r.URL.Path)
		}
		body, _ := io.ReadAll(r.Body)
		message := new(collector.ExportTraceServiceRequest)
		if err := proto.Unmarshal(body, message); err != nil {
			t.Error(err)
		}
		received <- message
		w.Header().Set("Content-Type", "application/x-protobuf")
	}))
	defer collectorServer.Close()
	t.Setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collectorServer.URL)
	t.Setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "")
	t.Setenv("OTEL_TRACES_SAMPLER", "always_on")
	t.Setenv("OTEL_TRACES_EXPORTER", "otlp")
	t.Setenv("OTEL_SDK_DISABLED", "false")
	previous := otel.GetTracerProvider()
	previousPropagator := otel.GetTextMapPropagator()
	defer otel.SetTracerProvider(previous)
	defer otel.SetTextMapPropagator(previousPropagator)
	runtime, err := Init(context.Background(), "test-service")
	if err != nil {
		t.Fatal(err)
	}
	_, span := runtime.TracerProvider.Tracer(Scope).Start(context.Background(), "finished before shutdown")
	span.End()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := runtime.TracerProvider.Shutdown(ctx); err != nil {
		t.Fatal(err)
	}
	select {
	case message := <-received:
		if len(message.ResourceSpans) != 1 || message.ResourceSpans[0].ScopeSpans[0].Spans[0].Name != "finished before shutdown" {
			t.Fatal("shutdown did not export the finished span")
		}
	case <-ctx.Done():
		t.Fatal("no OTLP trace received")
	}
}

type blockedExporter struct {
	entered chan struct{}
	release chan struct{}
}

func (e blockedExporter) ExportSpans(ctx context.Context, _ []sdktrace.ReadOnlySpan) error {
	select {
	case e.entered <- struct{}{}:
	default:
	}
	select {
	case <-e.release:
		return errors.New("collector unavailable")
	case <-ctx.Done():
		return ctx.Err()
	}
}
func (blockedExporter) Shutdown(context.Context) error { return nil }

func TestCollectorFailureDoesNotBlockApplication(t *testing.T) {
	exporter := blockedExporter{entered: make(chan struct{}, 1), release: make(chan struct{})}
	provider := sdktrace.NewTracerProvider(sdktrace.WithBatcher(exporter, sdktrace.WithMaxExportBatchSize(1)))
	defer func() {
		close(exporter.release)
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	handler := HTTPHandler(provider, "/healthy", http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "http://example.test/healthy", nil))
	select {
	case <-exporter.entered:
	case <-time.After(time.Second):
		t.Fatal("export did not start")
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		handler.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "http://example.test/healthy", nil))
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("application blocked on collector")
	}
}
