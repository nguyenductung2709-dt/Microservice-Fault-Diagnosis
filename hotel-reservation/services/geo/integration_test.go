package geo

import (
	"context"
	"net"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"go.opentelemetry.io/otel/trace"
)

func TestGeoIndexLoggingIntegration(t *testing.T) {
	addr := os.Getenv("GEO_TEST_MONGO_ADDR")
	if addr == "" {
		t.Skip("requires GEO_TEST_MONGO_ADDR")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	client, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+addr))
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := client.Disconnect(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	db := client.Database("geo_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	for _, scenario := range []string{"loaded", "malformed", "unreachable"} {
		t.Run(scenario, func(t *testing.T) {
			output, _, exporter := geoLogging(t)
			collection := db.Collection(scenario)
			switch scenario {
			case "loaded":
				if _, err := collection.InsertOne(ctx, point{Pid: "private-hotel", Plat: 37.78, Plon: -122.41}); err != nil {
					t.Fatal(err)
				}
			case "malformed":
				if _, err := collection.InsertOne(ctx, bson.M{"hotelId": "private-hotel", "lat": "private-not-a-number", "lon": 0}); err != nil {
					t.Fatal(err)
				}
			case "unreachable":
				closed, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				address := closed.Addr().String()
				if err := closed.Close(); err != nil {
					t.Fatal(err)
				}
				broken, err := mongo.Connect(ctx, options.Client().ApplyURI("mongodb://"+address).SetServerSelectionTimeout(100*time.Millisecond))
				if err != nil {
					t.Fatal(err)
				}
				defer func() {
					if err := broken.Disconnect(context.Background()); err != nil {
						t.Error(err)
					}
				}()
				collection = broken.Database(db.Name()).Collection(scenario)
			}
			index, err := loadGeoIndex(ctx, collection)
			if scenario == "loaded" {
				if err != nil || index == nil {
					t.Fatalf("index=%v err=%v", index, err)
				}
			} else if err == nil || index != nil {
				t.Fatalf("must reject failed index: index=%v err=%v", index, err)
			}
			records := geoRecords(t, output)
			if len(records) != 1 {
				t.Fatal(records)
			}
			r := records[0]
			if scenario == "loaded" {
				if r["event"] != "geo.index.loaded" || r["loaded_record_count"] != float64(1) {
					t.Fatal(r)
				}
			} else {
				if r["event"] != "dependency.failed" || r["dependency.name"] != "mongodb-geo" {
					t.Fatal(r)
				}
				want := "internal"
				if scenario == "unreachable" {
					want = "timeout"
				}
				if r["error.type"] != want {
					t.Fatal(r)
				}
			}
			spans := exporter.GetSpans()
			if len(spans) != 1 || spans[0].SpanKind != trace.SpanKindClient || r["span_id"] != spans[0].SpanContext.SpanID().String() {
				t.Fatal("index log must use its MongoDB dependency span")
			}
		})
	}
}
