package reservation

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type failingStore struct {
	reservationStore
	operation string
	err       error
}

func (s failingStore) capacity(ctx context.Context, id string) (int, error) {
	if s.operation == "capacity" {
		return 0, s.err
	}
	return s.reservationStore.capacity(ctx, id)
}
func (s failingStore) overlapping(ctx context.Context, id, in, out string) ([]reservation, error) {
	if s.operation == "counts" {
		return nil, s.err
	}
	return s.reservationStore.overlapping(ctx, id, in, out)
}

type failingCache struct{ err error }

func (c failingCache) GetMulti([]string) (map[string]*memcache.Item, error) { return nil, c.err }
func (c failingCache) Set(*memcache.Item) error                             { return c.err }

func reservationLogContext(t *testing.T) (context.Context, *bytes.Buffer, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(bytes.Buffer)
	logger := observability.NewLogger(output, resource.NewSchemaless(attribute.String("service.name", "reservation")))
	exporter := tracetest.NewInMemoryExporter()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
	previous := otel.GetTracerProvider()
	otel.SetTracerProvider(provider)
	ctx, span := provider.Tracer(observability.Scope).Start(logger.WithContext(context.Background()), "reservation RPC", trace.WithSpanKind(trace.SpanKindServer))
	t.Cleanup(func() {
		span.End()
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
		otel.SetTracerProvider(previous)
	})
	return ctx, output, exporter
}

func reservationRecords(t *testing.T, output *bytes.Buffer) []map[string]any {
	t.Helper()
	if strings.Contains(output.String(), "sensitive") {
		t.Fatal("guest, dates or raw error data leaked into logs")
	}
	var records []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(output.String()), "\n") {
		if line == "" {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatal(err)
		}
		if record["service.name"] != "reservation" || record["trace_id"] == nil || record["span_id"] == nil {
			t.Fatalf("missing identity/correlation: %v", record)
		}
		records = append(records, record)
	}
	return records
}

func TestBookingDecisionLogs(t *testing.T) {
	ctx, output, _ := reservationLogContext(t)
	s, store, _ := inventoryServer(1)
	req := request("2030-06-01", "2030-06-03", 1)
	req.CustomerName = "sensitive-customer"
	if _, err := s.MakeReservation(ctx, req); err != nil {
		t.Fatal(err)
	}
	if _, err := s.MakeReservation(ctx, req); err != nil {
		t.Fatal(err)
	}
	store.insertError = errors.New("sensitive-write-error")
	req.InDate, req.OutDate = "2030-07-01", "2030-07-02"
	if _, err := s.MakeReservation(ctx, req); status.Code(err) != codes.Internal {
		t.Fatal(err)
	}
	req.InDate = "sensitive-invalid-date"
	if _, err := s.MakeReservation(ctx, req); status.Code(err) != codes.InvalidArgument {
		t.Fatal(err)
	}
	if _, err := s.MakeReservation(ctx, nil); status.Code(err) != codes.InvalidArgument {
		t.Fatal(err)
	}
	var decisions []map[string]any
	for _, record := range reservationRecords(t, output) {
		if strings.HasPrefix(record["event"].(string), "booking.") {
			decisions = append(decisions, record)
		}
	}
	if len(decisions) != 5 {
		t.Fatalf("wanted one decision per attempt, got %d", len(decisions))
	}
	for i, expected := range []struct{ event, reason, level string }{
		{"booking.accepted", "reserved", "info"},
		{"booking.rejected", "insufficient_availability", "info"},
		{"booking.failed", "dependency_failed", "error"},
		{"booking.rejected", "invalid_request", "warn"},
		{"booking.rejected", "invalid_request", "warn"},
	} {
		r := decisions[i]
		if r["event"] != expected.event || r["reason"] != expected.reason || r["level"] != expected.level {
			t.Fatalf("wrong booking decision: %v", r)
		}
		if r["span_id"] != trace.SpanContextFromContext(ctx).SpanID().String() {
			t.Fatal("decision must use server span")
		}
	}
	if decisions[0]["hotel.id"] != "1" || decisions[0]["room_count"] != float64(1) || decisions[0]["night_count"] != float64(2) {
		t.Fatal("missing safe booking context")
	}
}

func TestDependencyFailuresLogOnTheirOwnSpans(t *testing.T) {
	for _, operation := range []string{"capacity", "counts", "insert"} {
		t.Run(operation, func(t *testing.T) {
			ctx, output, exporter := reservationLogContext(t)
			s, store, _ := inventoryServer(1)
			failure := status.Error(codes.DeadlineExceeded, "sensitive-database-address-and-query")
			if operation == "insert" {
				store.insertError = failure
			} else {
				s.store = failingStore{store, operation, failure}
			}
			if _, err := s.MakeReservation(ctx, request("2030-06-01", "2030-06-03", 1)); status.Code(err) != codes.Internal {
				t.Fatal(err)
			}
			var dependencies []map[string]any
			for _, record := range reservationRecords(t, output) {
				if record["event"] == "dependency.failed" {
					dependencies = append(dependencies, record)
				}
			}
			if len(dependencies) != 1 {
				t.Fatalf("wanted exactly one failure detail, got %d", len(dependencies))
			}
			r := dependencies[0]
			if r["operation"] != "mongodb_reservation_"+operation || r["dependency.name"] != "mongodb-reservation" || r["error.type"] != "timeout" || r["level"] != "error" || r["fallback"] != false {
				t.Fatalf("wrong dependency details: %v", r)
			}
			matched := false
			for _, span := range exporter.GetSpans() {
				if span.SpanKind == trace.SpanKindClient && span.SpanContext.SpanID().String() == r["span_id"] && span.Parent.SpanID() == trace.SpanContextFromContext(ctx).SpanID() {
					matched = true
				}
			}
			if !matched {
				t.Fatal("dependency log must identify its own child span")
			}
			if len(store.bookings) != 0 {
				t.Fatal("failed operation persisted booking")
			}
		})
	}
}

func TestCacheFailureFallbackAndExpectedMissLogging(t *testing.T) {
	ctx, output, exporter := reservationLogContext(t)
	s, _, _ := inventoryServer(1)
	// A cold cache and an unknown hotel are normal reads, not dependency failures.
	if _, err := s.CheckAvailability(ctx, request("2030-06-01", "2030-06-02", 1)); err != nil {
		t.Fatal(err)
	}
	unknown := request("2030-06-01", "2030-06-02", 1)
	unknown.HotelId = []string{"unknown"}
	if _, err := s.CheckAvailability(ctx, unknown); err != nil {
		t.Fatal(err)
	}
	if output.Len() != 0 {
		t.Fatal("cache miss or unknown hotel logged as failure")
	}
	s.cache = failingCache{errors.New("sensitive-cache-error")}
	result, err := s.CheckAvailability(ctx, request("2030-06-01", "2030-06-02", 1))
	if err != nil || len(result.HotelId) != 1 {
		t.Fatal("cache outage broke MongoDB fallback")
	}
	result, err = s.MakeReservation(ctx, request("2030-06-01", "2030-06-02", 1))
	if err != nil || len(result.HotelId) != 1 {
		t.Fatal("cache outage prevented booking")
	}
	records := reservationRecords(t, output)
	dependencies := 0
	for _, record := range records {
		if record["event"] != "dependency.failed" {
			continue
		}
		dependencies++
		if record["dependency.name"] != "memcached-reserve" || record["level"] != "warn" || record["fallback"] != true {
			t.Fatal("cache failure must identify fallback")
		}
		matched := false
		for _, span := range exporter.GetSpans() {
			if span.SpanContext.SpanID().String() == record["span_id"] && span.SpanKind == trace.SpanKindClient {
				matched = true
			}
		}
		if !matched {
			t.Fatal("cache log lost its dependency span")
		}
	}
	if dependencies != 2 {
		t.Fatalf("wanted one failure per cache operation (read and batched write), got %d", dependencies)
	}
	if records[len(records)-1]["event"] != "booking.accepted" {
		t.Fatal("successful fallback booking logged as failed")
	}
}
