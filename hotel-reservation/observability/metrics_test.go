package observability

import (
	"context"
	"errors"
	"go.opentelemetry.io/otel"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"sync"
	"testing"

	"github.com/prometheus/common/expfmt"
	"github.com/prometheus/common/model"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
)

func TestRuntimeMetricsRetainIdentityAcrossRegistries(t *testing.T) {
	// Independent runtimes must not share a default registry or overwrite one
	// another's identity. Scrape both after creating them to detect that failure.
	handlers := make(map[string]http.Handler)
	for _, service := range []string{"frontend", "reservation"} {
		provider, handler, _, err := newMetrics(resource.NewSchemaless(
			attribute.String("service.name", service),
			attribute.String("service.version", "runtime-test"),
			attribute.String("deployment.environment.name", "test"),
		))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = provider.Shutdown(context.Background()) })
		handlers[service] = handler
	}
	runtime.GC()
	for service, handler := range handlers {
		t.Run(service, func(t *testing.T) {
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "/metrics", nil))
			if response.Code != http.StatusOK {
				t.Fatalf("metrics status=%d: %s", response.Code, response.Body.String())
			}
			parser := expfmt.NewTextParser(model.UTF8Validation)
			families, err := parser.TextToMetricFamilies(strings.NewReader(response.Body.String()))
			if err != nil {
				t.Fatal(err)
			}
			for _, name := range []string{"go_goroutines", "go_memstats_heap_alloc_bytes", "go_gc_duration_seconds"} {
				if families[name] == nil {
					t.Fatalf("missing runtime metric %s", name)
				}
			}
			if families["go_goroutines"].Metric[0].GetGauge().GetValue() < 1 ||
				families["go_memstats_heap_alloc_bytes"].Metric[0].GetGauge().GetValue() <= 0 ||
				families["go_gc_duration_seconds"].Metric[0].GetSummary().GetSampleCount() < 1 {
				t.Fatal("expected live goroutine, heap, and GC observations")
			}
			if runtime.GOOS == "linux" {
				for _, name := range []string{"process_cpu_seconds_total", "process_resident_memory_bytes", "process_start_time_seconds"} {
					if families[name] == nil {
						t.Fatalf("missing Linux process metric %s", name)
					}
				}
			}
			for name, family := range families {
				for _, sample := range family.Metric {
					labels := make(map[string]string)
					for _, label := range sample.Label {
						labels[label.GetName()] = label.GetValue()
					}
					if labels["service_name"] != service || labels["service_version"] != "runtime-test" ||
						labels["deployment_environment_name"] != "test" {
						t.Errorf("%s has inconsistent identity: %v", name, labels)
					}
				}
			}
		})
	}
}

func TestRequestMetricsExportHTTPAndGRPC(t *testing.T) {
	res := resource.NewSchemaless(
		attribute.String("service.name", "test-service"),
		attribute.String("service.version", "test-version"),
		attribute.String("deployment.environment.name", "test"),
	)
	provider, handler, metrics, err := newMetrics(res)
	if err != nil {
		t.Fatal(err)
	}
	previous := activeRequestMetrics.Swap(metrics)
	t.Cleanup(func() {
		activeRequestMetrics.Store(previous)
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Errorf("shut down metric provider: %v", err)
		}
	})

	recordHTTP(context.Background(), "GET", "/hotels", "success", 200, "")
	recordGRPC(context.Background(), "geo.Geo", "Nearby", 0, "success", "")

	response := httptest.NewRecorder()
	handler.ServeHTTP(response, httptest.NewRequest("GET", "/metrics", nil))
	if response.Code != 200 {
		t.Fatalf("metrics endpoint status = %d, want 200", response.Code)
	}
	body := response.Body.String()
	for _, want := range []string{
		"http_server_request_count_total",
		`http_request_method="GET"`,
		`http_route="/hotels"`,
		`http_response_status_code="200"`,
		"rpc_server_call_count_total",
		`rpc_service="geo.Geo"`,
		`rpc_method="Nearby"`,
		`service_name="test-service"`,
	} {
		if !strings.Contains(body, want) {
			t.Errorf("metrics output does not contain %q:\n%s", want, body)
		}
	}
}

// A sampling decision must not erase dependency counts. Repeated End calls must
// not inflate work per request, and concurrent children keep the parent RPC scope.
func TestDependencyMetricsAreUnsampledScopedAndCountEachOperationOnce(t *testing.T) {
	provider, handler, metrics, err := newMetrics(resource.NewSchemaless(attribute.String("service.name", "profile")))
	if err != nil {
		t.Fatal(err)
	}
	previousMetrics := activeRequestMetrics.Swap(metrics)
	previousTracer := otel.GetTracerProvider()
	tracer := sdktrace.NewTracerProvider(sdktrace.WithSampler(sdktrace.NeverSample()))
	otel.SetTracerProvider(tracer)
	t.Cleanup(func() {
		activeRequestMetrics.Store(previousMetrics)
		otel.SetTracerProvider(previousTracer)
		_ = provider.Shutdown(context.Background())
		_ = tracer.Shutdown(context.Background())
	})
	ctx, cancel := context.WithCancel(context.WithValue(context.Background(), rpcMethodKey{}, "/profile.Profile/GetProfiles"))
	cancel()
	var workers sync.WaitGroup
	for i := 0; i < 20; i++ {
		workers.Add(1)
		go func(failed bool) {
			defer workers.Done()
			_, span := StartDependency(ctx, "mongo_profile", "mongodb", "mongodb-profile")
			if span.IsRecording() {
				t.Error("test span unexpectedly sampled")
			}
			if failed {
				RecordError(span, errors.New("internal failure"))
			}
			span.End()
			span.End()
		}(i%2 == 0)
	}
	workers.Wait()
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, httptest.NewRequest("GET", "/metrics", nil))
	parser := expfmt.NewTextParser(model.UTF8Validation)
	families, err := parser.TextToMetricFamilies(strings.NewReader(response.Body.String()))
	if err != nil {
		t.Fatal(err)
	}
	family := families["dependency_operation_duration_seconds"]
	if family == nil {
		t.Fatal("dependency histogram missing")
	}
	counts := map[string]uint64{}
	for _, sample := range family.Metric {
		labels := map[string]string{}
		for _, label := range sample.Label {
			labels[label.GetName()] = label.GetValue()
		}
		if labels["dependency_operation"] != "mongo_profile" || labels["dependency_name"] != "mongodb-profile" ||
			labels["parent_rpc_service"] != "profile.Profile" || labels["parent_rpc_method"] != "GetProfiles" {
			t.Fatalf("wrong operation/request scope: %v", labels)
		}
		if _, leaked := labels["trace_id"]; leaked {
			t.Fatal("unbounded trace identity in metric")
		}
		counts[labels["outcome"]] += sample.GetHistogram().GetSampleCount()
		if sample.GetHistogram().GetSampleSum() < 0 {
			t.Fatal("negative duration")
		}
	}
	if counts["success"] != 10 || counts["error"] != 10 {
		t.Fatalf("operation counts %v, want ten each", counts)
	}
}
