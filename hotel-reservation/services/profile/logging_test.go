package profile

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/bradfitz/gomemcache/memcache"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	pb "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/profile/proto"
	"github.com/rs/zerolog/log"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type profileLogBuffer struct {
	sync.Mutex
	bytes.Buffer
}

func (b *profileLogBuffer) Write(p []byte) (int, error) {
	b.Lock()
	defer b.Unlock()
	return b.Buffer.Write(p)
}
func (b *profileLogBuffer) snapshot() string { b.Lock(); defer b.Unlock(); return b.String() }

func profileLogging(t *testing.T) (*profileLogBuffer, *sdktrace.TracerProvider, *tracetest.InMemoryExporter) {
	t.Helper()
	output := new(profileLogBuffer)
	var writer io.Writer = output
	if os.Getenv("PROFILE_LOG_CAPTURE") == "1" {
		writer = io.MultiWriter(output, os.Stdout)
	}
	previous, previousProvider := log.Logger, otel.GetTracerProvider()
	log.Logger = observability.NewLogger(writer, resource.NewSchemaless(attribute.String("service.name", "profile")))
	exporter := tracetest.NewInMemoryExporter()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSyncer(exporter))
	otel.SetTracerProvider(provider)
	t.Cleanup(func() {
		if err := provider.Shutdown(context.Background()); err != nil {
			t.Error(err)
		}
		log.Logger = previous
		otel.SetTracerProvider(previousProvider)
	})
	return output, provider, exporter
}

func profileRecords(t *testing.T, output *profileLogBuffer) []map[string]any {
	t.Helper()
	raw := output.snapshot()
	if strings.Contains(raw, "private-") {
		t.Fatal("request, profile or raw error data leaked")
	}
	var records []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(raw), "\n") {
		if line == "" {
			continue
		}
		var record map[string]any
		if err := json.Unmarshal([]byte(line), &record); err != nil {
			t.Fatal(err)
		}
		if record["service.name"] != "profile" || record["trace_id"] == nil || record["span_id"] == nil {
			t.Fatalf("missing identity/correlation: %v", record)
		}
		records = append(records, record)
	}
	return records
}

type fixtureProfileStore struct {
	hotels map[string]*pb.Hotel
	err    error
	calls  atomic.Int64
}

func (s *fixtureProfileStore) profile(_ context.Context, id string) (*pb.Hotel, error) {
	s.calls.Add(1)
	if s.err != nil {
		return nil, s.err
	}
	if hotel := s.hotels[id]; hotel != nil {
		return hotel, nil
	}
	return nil, mongo.ErrNoDocuments
}

type fixtureProfileCache struct {
	sync.Mutex
	items                 map[string]*memcache.Item
	readError, writeError error
}

func (c *fixtureProfileCache) GetMulti(keys []string) (map[string]*memcache.Item, error) {
	c.Lock()
	defer c.Unlock()
	if c.readError != nil {
		return nil, c.readError
	}
	items := map[string]*memcache.Item{}
	for _, key := range keys {
		if item := c.items[key]; item != nil {
			items[key] = item
		}
	}
	return items, nil
}
func (c *fixtureProfileCache) Set(item *memcache.Item) error {
	c.Lock()
	defer c.Unlock()
	if c.writeError != nil {
		return c.writeError
	}
	c.items[item.Key] = item
	return nil
}

func profileTestClient(t *testing.T, s *Server, provider trace.TracerProvider) pb.ProfileClient {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := grpc.NewServer(observability.GRPCServerOption(provider))
	pb.RegisterProfileServer(server, s)
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		if err := server.Serve(listener); err != nil && err != grpc.ErrServerStopped {
			t.Errorf("serve gRPC: %v", err)
		}
	}()
	t.Cleanup(func() { server.GracefulStop(); <-stopped })
	conn, err := dialer.Dial(listener.Addr().String(), dialer.WithTracerProvider(provider))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := conn.Close(); err != nil {
			t.Error(err)
		}
	})
	return pb.NewProfileClient(conn)
}

func waitProfileCompletion(t *testing.T, output *profileLogBuffer, exporter *tracetest.InMemoryExporter) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		for _, span := range exporter.GetSpans() {
			if span.SpanKind == trace.SpanKindServer && strings.Contains(output.snapshot(), `"event":"rpc.server.completed"`) {
				return
			}
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatal("server completion did not finish")
}

func TestProfileLoggingOverGRPC(t *testing.T) {
	for _, scenario := range []string{"cold", "warm", "missing", "partial", "cache_read_failure", "cache_write_failure", "cache_miss_sentinel", "malformed_cache", "null_cache", "mismatched_cache", "mongo_timeout", "mongo_unavailable", "mongo_decode_error", "invalid_profile", "duplicate_ids", "empty_request"} {
		t.Run(scenario, func(t *testing.T) {
			output, provider, exporter := profileLogging(t)
			id := "private-hotel"
			hotel := &pb.Hotel{Id: id, Name: "private-name", PhoneNumber: "private-phone", Description: "private-description", Address: &pb.Address{StreetName: "private-street", City: "private-city", Lat: 37.78, Lon: -122.41}}
			store := &fixtureProfileStore{hotels: map[string]*pb.Hotel{id: hotel}}
			cache := &fixtureProfileCache{items: map[string]*memcache.Item{}}
			wantCode, wantHits, wantMisses, wantProfiles, wantMissing, wantInvalid, wantWrites := codes.OK, 0, 1, 1, 0, 0, 0
			wantFallback := false
			request := &pb.Request{HotelIds: []string{id}, Locale: "private-locale"}
			switch scenario {
			case "warm":
				raw, _ := json.Marshal(hotel)
				cache.items[id] = &memcache.Item{Key: id, Value: raw}
				wantHits, wantMisses = 1, 0
			case "missing":
				store.hotels = nil
				wantProfiles, wantMissing = 0, 1
			case "partial":
				request.HotelIds = append(request.HotelIds, "private-missing")
				wantMisses, wantMissing = 2, 1
			case "cache_read_failure":
				cache.readError = &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}
				wantFallback = true
			case "cache_write_failure":
				cache.writeError = &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}
				wantFallback, wantWrites = true, 1
			case "cache_miss_sentinel":
				cache.readError = memcache.ErrCacheMiss
			case "malformed_cache":
				cache.items[id] = &memcache.Item{Key: id, Value: []byte("private-invalid-json")}
				wantFallback, wantInvalid = true, 1
			case "null_cache":
				cache.items[id] = &memcache.Item{Key: id, Value: []byte("null")}
				wantFallback, wantInvalid = true, 1
			case "mismatched_cache":
				raw, _ := json.Marshal(&pb.Hotel{Id: "private-other", Address: &pb.Address{City: "private-city"}})
				cache.items[id] = &memcache.Item{Key: id, Value: raw}
				wantFallback, wantInvalid = true, 1
			case "mongo_timeout":
				store.err = context.DeadlineExceeded
				wantCode, wantProfiles = codes.DeadlineExceeded, 0
			case "mongo_unavailable":
				store.err = &net.OpError{Op: "dial", Net: "tcp", Err: syscall.ECONNREFUSED}
				wantCode, wantProfiles = codes.Unavailable, 0
			case "mongo_decode_error":
				store.err = errors.New("private-error-body")
				wantCode, wantProfiles = codes.Internal, 0
			case "invalid_profile":
				store.hotels[id] = &pb.Hotel{Id: id}
				wantCode, wantProfiles = codes.Internal, 0
			case "duplicate_ids":
				request.HotelIds = append(request.HotelIds, id)
			case "empty_request":
				request.HotelIds = nil
				wantMisses, wantProfiles = 0, 0
			}
			client := profileTestClient(t, &Server{store: store, cache: cache}, provider)
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			result, err := client.GetProfiles(ctx, request)
			if status.Code(err) != wantCode || len(result.GetHotels()) != wantProfiles {
				t.Fatalf("result=%v err=%v", result, err)
			}
			for _, hotel := range result.GetHotels() {
				if hotel == nil || hotel.Id != id || hotel.Address == nil {
					t.Fatal("null, mismatched or incomplete profile returned")
				}
			}
			waitProfileCompletion(t, output, exporter)
			records := profileRecords(t, output)
			var summary map[string]any
			for _, r := range records {
				if r["event"] == "profile.lookup.completed" || r["event"] == "profile.lookup.failed" {
					if summary != nil {
						t.Fatal("duplicate lookup summary")
					}
					summary = r
				}
			}
			for field, want := range map[string]any{"cache_hit_hotel_count": float64(wantHits), "cache_miss_hotel_count": float64(wantMisses), "returned_profile_count": float64(wantProfiles), "missing_profile_count": float64(wantMissing), "invalid_cache_entry_count": float64(wantInvalid), "cache_write_failure_count": float64(wantWrites), "cache_fallback": wantFallback} {
				if summary[field] != want {
					t.Errorf("%s=%v want %v", field, summary[field], want)
				}
			}
			if scenario == "partial" && summary["outcome"] != "partial" {
				t.Fatal(summary)
			}
			if scenario == "missing" && summary["outcome"] != "empty" {
				t.Fatal(summary)
			}
			if store.calls.Load() != int64(wantMisses) {
				t.Fatalf("database calls=%d want %d", store.calls.Load(), wantMisses)
			}
			if (wantCode != codes.OK || scenario == "missing") && len(cache.items) != 0 {
				t.Fatal("missing/failed profile was cached")
			}
			failures := 0
			for _, r := range records {
				if r["event"] == "dependency.failed" {
					failures++
					if r["dependency.name"] == "memcached-profile" && (r["level"] != "warn" || r["fallback"] != true || r["error.type"] != "unavailable") {
						t.Fatal(r)
					}
				}
				matched := false
				for _, span := range exporter.GetSpans() {
					if r["span_id"] == span.SpanContext.SpanID().String() && r["trace_id"] == span.SpanContext.TraceID().String() {
						kind := trace.SpanKindServer
						if r["event"] == "dependency.failed" {
							kind = trace.SpanKindClient
						}
						matched = span.SpanKind == kind
					}
				}
				if !matched {
					t.Fatalf("wrong active span: %v", r)
				}
			}
			wantFailures := 0
			if wantCode != codes.OK || scenario == "cache_read_failure" || scenario == "cache_write_failure" {
				wantFailures = 1
			}
			if failures != wantFailures {
				t.Fatalf("dependency failures=%d want=%d", failures, wantFailures)
			}
		})
	}
}
func TestInvalidProfileRequestsAreRejected(t *testing.T) {
	output, provider, _ := profileLogging(t)
	ctx, span := provider.Tracer(observability.Scope).Start(context.Background(), "profile request")
	defer span.End()
	for _, request := range []*pb.Request{nil, {HotelIds: []string{""}}} {
		if _, err := new(Server).GetProfiles(ctx, request); status.Code(err) != codes.InvalidArgument {
			t.Fatal(err)
		}
	}
	for _, r := range profileRecords(t, output) {
		if r["event"] != "profile.lookup.failed" || r["outcome"] != "rejected" || r["level"] != "warn" {
			t.Fatal(r)
		}
	}
}

func TestProfileRecordCoordinatePrecision(t *testing.T) {
	raw, err := bson.Marshal(bson.M{"id": "hotel", "name": "name", "phoneNumber": "phone", "description": "description",
		"images":  bson.A{bson.M{"url": "image", "default": true}},
		"address": bson.M{"streetNumber": "12", "streetName": "Street", "city": "City", "state": "State", "country": "Country", "postalCode": "Code", "lat": 37.78, "lon": -122.41}})
	if err != nil {
		t.Fatal(err)
	}
	var record profileRecord
	if err := bson.Unmarshal(raw, &record); err != nil {
		t.Fatal(err)
	}
	hotel := record.hotel()
	if hotel.Id != "hotel" || hotel.Name != "name" || hotel.PhoneNumber != "phone" || hotel.Description != "description" || len(hotel.Images) != 1 || hotel.Images[0].Url != "image" || !hotel.Images[0].Default {
		t.Fatal("profile fields lost during storage conversion")
	}
	a := hotel.Address
	if a == nil || a.Lat != float32(37.78) || a.Lon != float32(-122.41) || a.StreetNumber != "12" || a.StreetName != "Street" || a.City != "City" || a.State != "State" || a.Country != "Country" || a.PostalCode != "Code" {
		t.Fatal("address fields lost during storage conversion")
	}
}
