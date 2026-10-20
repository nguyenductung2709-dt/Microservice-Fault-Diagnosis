package main

import (
	"context"
	"fmt"
	"strconv"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

type Hotel struct {
	Id          string   `bson:"id"`
	Name        string   `bson:"name"`
	PhoneNumber string   `bson:"phoneNumber"`
	Description string   `bson:"description"`
	Address     *Address `bson:"address"`
}

type Address struct {
	StreetNumber string  `bson:"streetNumber"`
	StreetName   string  `bson:"streetName"`
	City         string  `bson:"city"`
	State        string  `bson:"state"`
	Country      string  `bson:"country"`
	PostalCode   string  `bson:"postalCode"`
	Lat          float32 `bson:"lat"`
	Lon          float32 `bson:"lon"`
}

func initializeDatabase(ctx context.Context, url string) (*mongo.Client, func(), error) {
	logger := observability.Logger(ctx)

	newProfiles := []interface{}{
		Hotel{
			"1",
			"Clift Hotel",
			"(415) 775-4700",
			"A 6-minute walk from Union Square and 4 minutes from a Muni Metro station, this luxury hotel designed by Philippe Starck features an artsy furniture collection in the lobby, including work by Salvador Dali.",
			&Address{
				"495",
				"Geary St",
				"San Francisco",
				"CA",
				"United States",
				"94102",
				37.7867,
				-122.4112,
			},
		},
		Hotel{
			"2",
			"W San Francisco",
			"(415) 777-5300",
			"Less than a block from the Yerba Buena Center for the Arts, this trendy hotel is a 12-minute walk from Union Square.",
			&Address{
				"181",
				"3rd St",
				"San Francisco",
				"CA",
				"United States",
				"94103",
				37.7854,
				-122.4005,
			},
		},
		Hotel{
			"3",
			"Hotel Zetta",
			"(415) 543-8555",
			"A 3-minute walk from the Powell Street cable-car turnaround and BART rail station, this hip hotel 9 minutes from Union Square combines high-tech lodging with artsy touches.",
			&Address{
				"55",
				"5th St",
				"San Francisco",
				"CA",
				"United States",
				"94103",
				37.7834,
				-122.4071,
			},
		},
		Hotel{
			"4",
			"Hotel Vitale",
			"(415) 278-3700",
			"This waterfront hotel with Bay Bridge views is 3 blocks from the Financial District and a 4-minute walk from the Ferry Building.",
			&Address{
				"8",
				"Mission St",
				"San Francisco",
				"CA",
				"United States",
				"94105",
				37.7936,
				-122.3930,
			},
		},
		Hotel{
			"5",
			"Phoenix Hotel",
			"(415) 776-1380",
			"Located in the Tenderloin neighborhood, a 10-minute walk from a BART rail station, this retro motor lodge has hosted many rock musicians and other celebrities since the 1950s. It’s a 4-minute walk from the historic Great American Music Hall nightclub.",
			&Address{
				"601",
				"Eddy St",
				"San Francisco",
				"CA",
				"United States",
				"94109",
				37.7831,
				-122.4181,
			},
		},
		Hotel{
			"6",
			"St. Regis San Francisco",
			"(415) 284-4000",
			"St. Regis Museum Tower is a 42-story, 484 ft skyscraper in the South of Market district of San Francisco, California, adjacent to Yerba Buena Gardens, Moscone Center, PacBell Building and the San Francisco Museum of Modern Art.",
			&Address{
				"125",
				"3rd St",
				"San Francisco",
				"CA",
				"United States",
				"94109",
				37.7863,
				-122.4015,
			},
		},
	}

	for i := 7; i <= 80; i++ {
		hotelID := strconv.Itoa(i)
		phoneNumber := fmt.Sprintf("(415) 284-40%s", hotelID)

		lat := 37.7835 + float32(i)/500.0*3
		lon := -122.41 + float32(i)/500.0*4

		newProfiles = append(
			newProfiles,
			Hotel{
				hotelID,
				"St. Regis San Francisco",
				phoneNumber,
				"St. Regis Museum Tower is a 42-story, 484 ft skyscraper in the South of Market district of San Francisco, California, adjacent to Yerba Buena Gardens, Moscone Center, PacBell Building and the San Francisco Museum of Modern Art.",
				&Address{
					"125",
					"3rd St",
					"San Francisco",
					"CA",
					"United States",
					"94109",
					lat,
					lon,
				},
			},
		)
	}

	uri := fmt.Sprintf("mongodb://%s", url)
	client, err := mongo.Connect(ctx, options.Client().ApplyURI(uri))
	if err != nil {
		return nil, nil, fmt.Errorf("initialize profile database client: %w", err)
	}
	logger.Info().Str("event", "dependency.client.initialized").Str("dependency.name", "mongodb-profile").Msg("Profile database client initialized")
	closeClient := func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := client.Disconnect(shutdown); err != nil {
			logger.Error().Str("event", "dependency.shutdown.failed").Str("dependency.name", "mongodb-profile").Str("error.type", observability.ErrorType(err)).Msg("Could not disconnect profile database client")
		}
	}
	seedCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	seedCtx, span := observability.StartDependency(seedCtx, "mongodb_profile_seed", "mongodb", "mongodb-profile")
	defer span.End()
	started := time.Now()
	collection := client.Database("profile-db").Collection("hotels")
	// A restart must not add another copy of the same seeded hotel profile.
	for _, item := range newProfiles {
		hotel := item.(Hotel)
		filter := bson.M{"id": hotel.Id}
		_, err := collection.UpdateOne(seedCtx, filter, bson.M{"$setOnInsert": hotel}, options.Update().SetUpsert(true))
		if err != nil {
			observability.RecordError(span, err)
			dependencyLogger := observability.Logger(seedCtx)
			dependencyLogger.Error().Str("event", "dependency.failed").Str("operation", "mongodb_profile_seed").Str("dependency.name", "mongodb-profile").
				Str("error.type", observability.ErrorType(err)).Float64("duration_ms", float64(time.Since(started))/float64(time.Millisecond)).Msg("Could not seed profile data")
			closeClient()
			return nil, nil, fmt.Errorf("seed profile data: %w", err)
		}
	}
	logger.Info().Str("event", "database.seed.completed").Str("dependency.name", "mongodb-profile").Int("seed_record_count", len(newProfiles)).Msg("Profile seed data is ready")
	return client, closeClient, nil
}
