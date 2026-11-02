package user

import (
	"context"
	"crypto/sha256"
	"fmt"
	"os"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
	"go.opentelemetry.io/otel/trace"
)

// Uses a unique database; never touches the application's credentials.
func TestUserDataLoggingIntegration(t *testing.T) {
	addr := os.Getenv("USER_TEST_MONGO_ADDR")
	if addr == "" {
		t.Skip("requires USER_TEST_MONGO_ADDR")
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
	db := client.Database("user_log_test_" + uuid.NewString())
	defer func() {
		if err := db.Drop(context.Background()); err != nil {
			t.Error(err)
		}
	}()
	for _, scenario := range []string{"loaded", "empty", "malformed"} {
		t.Run(scenario, func(t *testing.T) {
			output, _, exporter := userLogging(t)
			collection := db.Collection(scenario)
			hash := fmt.Sprintf("%x", sha256.Sum256([]byte("private-password")))
			if scenario != "empty" {
				if _, err := collection.InsertOne(ctx, User{Username: "private-user", Password: hash}); err != nil {
					t.Fatal(err)
				}
			}
			if scenario == "malformed" {
				if _, err := collection.InsertOne(ctx, bson.M{"username": bson.M{"private-field": "private-user"}, "password": "private-hash"}); err != nil {
					t.Fatal(err)
				}
			}
			users, err := loadUsers(ctx, collection)
			records := userRecords(t, output)
			if len(records) != 1 {
				t.Fatal(records)
			}
			r := records[0]
			if scenario == "malformed" {
				if err == nil || users != nil || r["event"] != "dependency.failed" || r["error.type"] != "internal" {
					t.Fatalf("decoding failure must not publish partial credentials: %v", r)
				}
			} else {
				if err != nil || users == nil || r["event"] != "user.data.loaded" || r["loaded_record_count"] != float64(len(users)) {
					t.Fatalf("unexpected load: event=%v err=%v", r, err)
				}
				if scenario == "loaded" && (len(users) != 1 || users["private-user"] != hash) {
					t.Fatal("loaded credentials were not preserved")
				}
				if scenario == "empty" && len(users) != 0 {
					t.Fatal("empty database should yield an initialized empty map")
				}
			}
			spans := exporter.GetSpans()
			if len(spans) != 1 || spans[0].SpanKind != trace.SpanKindClient || r["span_id"] != spans[0].SpanContext.SpanID().String() {
				t.Fatal("user load event must use its dependency span")
			}
		})
	}
}
