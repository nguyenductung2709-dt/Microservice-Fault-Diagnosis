package recommendation

import (
	"context"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"go.opentelemetry.io/otel/trace"
)

func TestRecommendationDataLoggingIntegration(t *testing.T) {
	addr := os.Getenv("RECOMMENDATION_TEST_MONGO_ADDR")
	if addr == "" {
		t.Skip("requires RECOMMENDATION_TEST_MONGO_ADDR")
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
	db := client.Database("recommendation_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	for _, scenario := range []string{"loaded", "empty", "malformed"} {
		t.Run(scenario, func(t *testing.T) {
			output, _, exporter := recommendationLogging(t)
			collection := db.Collection(scenario)
			hotel := Hotel{HId: "private-hotel", HLat: 37.78, HLon: -122.41, HRate: 4.2, HPrice: 150}
			if scenario != "empty" {
				if _, err := collection.InsertOne(ctx, hotel); err != nil {
					t.Fatal(err)
				}
			}
			if scenario == "malformed" {
				if _, err := collection.InsertOne(ctx, bson.M{"hotelId": "private-invalid-hotel", "rate": "private-not-a-number"}); err != nil {
					t.Fatal(err)
				}
			}
			hotels, err := loadRecommendations(ctx, collection)
			records := recommendationRecords(t, output)
			if len(records) != 1 {
				t.Fatal(records)
			}
			r := records[0]
			if scenario == "malformed" {
				if err == nil || hotels != nil || r["event"] != "dependency.failed" || r["error.type"] != "internal" {
					t.Fatalf("malformed data must not publish partial recommendations: %v", r)
				}
			} else {
				if err != nil || hotels == nil || r["event"] != "recommendation.data.loaded" || r["loaded_record_count"] != float64(len(hotels)) {
					t.Fatalf("unexpected load: event=%v err=%v", r, err)
				}
				if scenario == "loaded" && (len(hotels) != 1 || hotels[hotel.HId] != hotel) {
					t.Fatal("loaded hotel data must be preserved")
				}
				if scenario == "empty" && len(hotels) != 0 {
					t.Fatal("empty database should yield an initialized empty map")
				}
			}
			spans := exporter.GetSpans()
			if len(spans) != 1 || spans[0].SpanKind != trace.SpanKindClient || r["span_id"] != spans[0].SpanContext.SpanID().String() {
				t.Fatal("data load event must use its MongoDB dependency span")
			}
		})
	}
}
