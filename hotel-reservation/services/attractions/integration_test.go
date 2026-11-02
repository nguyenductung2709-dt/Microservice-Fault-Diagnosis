package attractions

import (
	"context"
	"errors"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/hailocab/go-geoindex"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"go.opentelemetry.io/otel/trace"
)

// Real MongoDB checks use a unique database and never modify application data.
func TestAttractionsStorageLoggingIntegration(t *testing.T) {
	addr := os.Getenv("ATTRACTIONS_TEST_MONGO_ADDR")
	if addr == "" {
		t.Skip("requires ATTRACTIONS_TEST_MONGO_ADDR")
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
	db := client.Database("attractions_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	for category, idField := range map[string]string{"hotels": "hotelId", "restaurants": "restaurantId", "museums": "museumId", "cinemas": "cinemaId"} {
		for _, scenario := range []string{"loaded", "empty", "malformed", "invalid_coordinates"} {
			t.Run(category+"/"+scenario, func(t *testing.T) {
				output, _, exporter := attractionsLogging(t)
				collection := db.Collection(category + "_" + scenario)
				if scenario != "empty" {
					doc := bson.M{idField: "private-place", "lat": 37.78, "lon": -122.41, "restaurantName": "private-name", "rating": 4.2}
					switch scenario {
					case "malformed":
						doc["lat"] = "private-not-a-number"
					case "invalid_coordinates":
						doc["lat"] = 91.12345
					}
					if _, err := collection.InsertOne(ctx, doc); err != nil {
						t.Fatal(err)
					}
				}
				index, err := loadAttractionIndex(ctx, collection, category)
				records := attractionsRecords(t, output)
				if len(records) != 1 {
					t.Fatal(records)
				}
				r := records[0]
				if scenario == "malformed" || scenario == "invalid_coordinates" {
					if err == nil || index != nil || r["event"] != "dependency.failed" || r["error.type"] != "internal" {
						t.Fatalf("failed load must not publish a partial index: %v", r)
					}
				} else {
					want := 1
					if scenario == "empty" {
						want = 0
					}
					if err != nil || index == nil || r["event"] != "attractions.index.loaded" || r["loaded_record_count"] != float64(want) {
						t.Fatalf("unexpected load: %v err=%v", r, err)
					}
					points := index.KNearest(&geoindex.GeoPoint{Plat: 37.78, Plon: -122.41}, 5, geoindex.Km(10), func(geoindex.Point) bool { return true })
					if len(points) != want || (want == 1 && points[0].Id() != "private-place") {
						t.Fatal("loaded index must preserve the correct category's IDs and coordinates")
					}
				}
				spans := exporter.GetSpans()
				if len(spans) != 1 || spans[0].SpanKind != trace.SpanKindClient || r["span_id"] != spans[0].SpanContext.SpanID().String() {
					t.Fatal("index event must use MongoDB dependency span")
				}
			})
		}
	}
	for _, scenario := range []string{"loaded", "missing", "malformed"} {
		t.Run("hotel_lookup/"+scenario, func(t *testing.T) {
			output, provider, _ := attractionsLogging(t)
			requestCtx, span := provider.Tracer("test").Start(ctx, "request")
			defer span.End()
			collection := db.Collection("lookup_" + scenario)
			if scenario != "missing" {
				doc := bson.M{"hotelId": "private-hotel", "lat": 37.78, "lon": -122.41}
				if scenario == "malformed" {
					doc["lat"] = "private-invalid-latitude"
				}
				if _, err := collection.InsertOne(ctx, doc); err != nil {
					t.Fatal(err)
				}
			}
			s := &Server{store: mongoHotelStore{collection}}
			hotel, err := s.loadHotel(requestCtx, "mongo_restaurant", "restaurants", "private-hotel")
			switch scenario {
			case "loaded":
				if err != nil || hotel.Pid != "private-hotel" || hotel.Plat != 37.78 {
					t.Fatal("valid hotel location was not preserved")
				}
			case "missing":
				if !errors.Is(err, mongo.ErrNoDocuments) {
					t.Fatal("missing hotel must not fall back to zero coordinates")
				}
			case "malformed":
				if err == nil || len(attractionsRecords(t, output)) != 1 {
					t.Fatal("malformed hotel must emit a dependency failure")
				}
			}
		})
	}
}
