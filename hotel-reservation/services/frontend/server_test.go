package frontend

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	attractions "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/attractions/proto"
	reservation "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/reservation/proto"
	review "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/review/proto"
	user "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/user/proto"
	"google.golang.org/grpc"
)

type testUserClient struct {
	user.UserClient
	correct bool
}

func (c testUserClient) CheckUser(context.Context, *user.Request, ...grpc.CallOption) (*user.Result, error) {
	return &user.Result{Correct: c.correct}, nil
}

type testReservationClient struct {
	reservation.ReservationClient
	calls     int
	request   *reservation.Request
	available bool
}

func (c *testReservationClient) MakeReservation(_ context.Context, request *reservation.Request, _ ...grpc.CallOption) (*reservation.Result, error) {
	c.calls++
	c.request = request
	ids := []string{}
	if c.available {
		ids = request.HotelId
	}
	return &reservation.Result{HotelId: ids}, nil
}

type testReviewClient struct {
	review.ReviewClient
	err error
}

func (c testReviewClient) GetReviews(context.Context, *review.Request, ...grpc.CallOption) (*review.Result, error) {
	if c.err != nil {
		return nil, c.err
	}
	return &review.Result{Reviews: []*review.ReviewComm{{ReviewId: "1", Name: "Guest", Rating: 4.2, Description: "A lovely stay."}}}, nil
}

type testAttractionsClient struct{ attractions.AttractionsClient }

func (testAttractionsClient) NearbyRest(context.Context, *attractions.Request, ...grpc.CallOption) (*attractions.Result, error) {
	return &attractions.Result{AttractionIds: []string{"2", "5"}}, nil
}

func formRequest(path string, params url.Values) *http.Request {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(params.Encode()))
	r.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	return r
}

func bookingParams() url.Values {
	return url.Values{"username": {"demo"}, "password": {"secret"}, "hotelId": {"1"}, "inDate": {"2015-04-09"}, "outDate": {"2015-04-10"}, "number": {"2"}, "customerName": {"Test Guest"}}
}

func TestReservationRejectsInvalidCredentialsBeforeBooking(t *testing.T) {
	bookings := &testReservationClient{available: true}
	s := &Server{userClient: testUserClient{correct: false}, reservationClient: bookings}
	w := httptest.NewRecorder()
	s.reservationHandler(w, formRequest("/reservation", bookingParams()))
	if w.Code != http.StatusUnauthorized || bookings.calls != 0 {
		t.Fatalf("status=%d bookings=%d; invalid credentials must never create a booking", w.Code, bookings.calls)
	}
}

func TestReservationValidationAndConfirmation(t *testing.T) {
	tests := []struct {
		name, field, value string
		available          bool
		status             int
	}{
		{"success", "number", "2", true, http.StatusOK},
		{"sold out", "number", "2", false, http.StatusConflict},
		{"zero rooms", "number", "0", true, http.StatusBadRequest},
		{"negative rooms", "number", "-1", true, http.StatusBadRequest},
		{"invalid date", "inDate", "2015-02-30", true, http.StatusBadRequest},
		{"reversed dates", "outDate", "2015-04-08", true, http.StatusBadRequest},
		{"same day", "outDate", "2015-04-09", true, http.StatusBadRequest},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			bookings := &testReservationClient{available: tt.available}
			s := &Server{userClient: testUserClient{correct: true}, reservationClient: bookings}
			params := bookingParams()
			params.Set(tt.field, tt.value)
			w := httptest.NewRecorder()
			s.reservationHandler(w, formRequest("/reservation", params))
			if w.Code != tt.status {
				t.Fatalf("status=%d want=%d body=%s", w.Code, tt.status, w.Body.String())
			}
			if tt.status == http.StatusBadRequest && bookings.calls != 0 {
				t.Fatal("invalid request reached reservation service")
			}
			if tt.status == http.StatusOK && (bookings.request.RoomNumber != 2 || bookings.request.CustomerName != "Test Guest") {
				t.Fatal("booking details not forwarded")
			}
		})
	}
}

func TestReviewDetailsAndUpstreamFailure(t *testing.T) {
	for _, fail := range []bool{false, true} {
		client := testReviewClient{}
		if fail {
			client.err = errors.New("service unavailable")
		}
		s := &Server{userClient: testUserClient{correct: true}, reviewClient: client}
		w := httptest.NewRecorder()
		s.reviewHandler(w, formRequest("/review", bookingParams()))
		if fail {
			if w.Code != http.StatusBadGateway {
				t.Fatalf("status=%d", w.Code)
			}
		} else {
			var result struct {
				Reviews []struct{ Name, Description string }
			}
			if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil {
				t.Fatal(err)
			}
			if len(result.Reviews) != 1 || result.Reviews[0].Description != "A lovely stay." {
				t.Fatalf("missing review details: %s", w.Body.String())
			}
		}
	}
}

func TestAttractionIDsExposed(t *testing.T) {
	s := &Server{userClient: testUserClient{correct: true}, attractionsClient: testAttractionsClient{}}
	w := httptest.NewRecorder()
	s.restaurantHandler(w, formRequest("/restaurants", bookingParams()))
	var result struct {
		AttractionIDs []string `json:"attractionIds"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if len(result.AttractionIDs) != 2 || result.AttractionIDs[0] != "2" {
		t.Fatalf("missing attraction IDs: %s", w.Body.String())
	}
}

func TestLoginAcceptsPOSTForm(t *testing.T) {
	s := &Server{userClient: testUserClient{correct: true}}
	w := httptest.NewRecorder()
	s.userHandler(w, formRequest("/user", bookingParams()))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"success":true`) {
		t.Fatalf("login failed: %s", w.Body.String())
	}
}
