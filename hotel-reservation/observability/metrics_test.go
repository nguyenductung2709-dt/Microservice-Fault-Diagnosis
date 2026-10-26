package observability

import (
	"context"
	"net/http/httptest"
	"strings"
	"testing"

	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
)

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
