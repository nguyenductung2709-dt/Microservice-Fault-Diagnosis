package frontend

import (
	"context"
	"embed"
	"encoding/json"
	"fmt"
	"io/fs"
	"net/http"
	"strconv"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/dialer"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/registry"
	attractions "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/attractions/proto"
	profile "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/profile/proto"
	recommendation "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/recommendation/proto"
	reservation "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/reservation/proto"
	review "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/review/proto"
	search "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/search/proto"
	user "github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/services/user/proto"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	_ "github.com/mbobakov/grpc-consul-resolver"
	"github.com/rs/zerolog/log"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
)

var (
	//go:embed static/*
	content embed.FS
)

// Server implements frontend service
type Server struct {
	searchClient         search.SearchClient
	profileClient        profile.ProfileClient
	recommendationClient recommendation.RecommendationClient
	userClient           user.UserClient
	reviewClient         review.ReviewClient
	attractionsClient    attractions.AttractionsClient
	reservationClient    reservation.ReservationClient

	KnativeDns     string
	IpAddr         string
	ConsulAddr     string
	Port           int
	TracerProvider trace.TracerProvider
	Registry       *registry.Client
}

// Run the server
func (s *Server) Run(ctx context.Context) error {
	if s.Port == 0 {
		return fmt.Errorf("Server port must be set")
	}

	log.Info().Msg("Loading static content...")
	staticContent, err := fs.Sub(content, "static")
	if err != nil {
		return err
	}

	log.Info().Msg("Initializing gRPC clients...")
	if err := s.initSearchClient("srv-search"); err != nil {
		return err
	}

	if err := s.initProfileClient("srv-profile"); err != nil {
		return err
	}

	if err := s.initRecommendationClient("srv-recommendation"); err != nil {
		return err
	}

	if err := s.initUserClient("srv-user"); err != nil {
		return err
	}

	if err := s.initReservation("srv-reservation"); err != nil {
		return err
	}

	if err := s.initReviewClient("srv-review"); err != nil {
		return err
	}

	if err := s.initAttractionsClient("srv-attractions"); err != nil {
		return err
	}

	log.Info().Msg("Successful")

	log.Trace().Msg("frontend before mux")
	mux := http.NewServeMux()
	mux.Handle("/", observability.HTTPHandler(s.TracerProvider, "/", http.FileServer(http.FS(staticContent))))
	mux.Handle("/hotels", observability.HTTPHandler(s.TracerProvider, "/hotels", http.HandlerFunc(s.searchHandler)))
	mux.Handle("/recommendations", observability.HTTPHandler(s.TracerProvider, "/recommendations", http.HandlerFunc(s.recommendHandler)))
	mux.Handle("/user", observability.HTTPHandler(s.TracerProvider, "/user", http.HandlerFunc(s.userHandler)))
	mux.Handle("/review", observability.HTTPHandler(s.TracerProvider, "/review", http.HandlerFunc(s.reviewHandler)))
	mux.Handle("/restaurants", observability.HTTPHandler(s.TracerProvider, "/restaurants", http.HandlerFunc(s.restaurantHandler)))
	mux.Handle("/museums", observability.HTTPHandler(s.TracerProvider, "/museums", http.HandlerFunc(s.museumHandler)))
	mux.Handle("/cinema", observability.HTTPHandler(s.TracerProvider, "/cinema", http.HandlerFunc(s.cinemaHandler)))
	mux.Handle("/reservation", observability.HTTPHandler(s.TracerProvider, "/reservation", http.HandlerFunc(s.reservationHandler)))

	log.Trace().Msg("frontend starts serving")

	tlsconfig := tls.GetHttpsOpt()
	srv := &http.Server{
		Addr:    fmt.Sprintf(":%d", s.Port),
		Handler: mux,
	}
	if tlsconfig != nil {
		log.Info().Msg("Serving https")
		srv.TLSConfig = tlsconfig
		return observability.ServeHTTP(ctx, srv, true)
	} else {
		log.Info().Msg("Serving http")
		return observability.ServeHTTP(ctx, srv, false)
	}
}

func (s *Server) initSearchClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return fmt.Errorf("dialer error: %v", err)
	}
	s.searchClient = search.NewSearchClient(conn)
	return nil
}

func (s *Server) initReviewClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return err
	}
	s.reviewClient = review.NewReviewClient(conn)
	return nil
}

func (s *Server) initAttractionsClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return err
	}
	s.attractionsClient = attractions.NewAttractionsClient(conn)
	return nil
}

func (s *Server) initProfileClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return fmt.Errorf("dialer error: %v", err)
	}
	s.profileClient = profile.NewProfileClient(conn)
	return nil
}

func (s *Server) initRecommendationClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return fmt.Errorf("dialer error: %v", err)
	}
	s.recommendationClient = recommendation.NewRecommendationClient(conn)
	return nil
}

func (s *Server) initUserClient(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return fmt.Errorf("dialer error: %v", err)
	}
	s.userClient = user.NewUserClient(conn)
	return nil
}

func (s *Server) initReservation(name string) error {
	conn, err := s.getGprcConn(name)
	if err != nil {
		return fmt.Errorf("dialer error: %v", err)
	}
	s.reservationClient = reservation.NewReservationClient(conn)
	return nil
}

func (s *Server) getGprcConn(name string) (*grpc.ClientConn, error) {
	log.Info().Msg("get Grpc conn is :")
	log.Info().Msg(s.KnativeDns)
	log.Info().Msg(fmt.Sprintf("%s.%s", name, s.KnativeDns))

	if s.KnativeDns != "" {
		return dialer.Dial(
			fmt.Sprintf("consul://%s/%s.%s", s.ConsulAddr, name, s.KnativeDns),
			dialer.WithTracerProvider(s.TracerProvider))
	} else {
		return dialer.Dial(
			fmt.Sprintf("consul://%s/%s", s.ConsulAddr, name),
			dialer.WithTracerProvider(s.TracerProvider),
			dialer.WithBalancer(s.Registry.Client),
		)
	}
}

func (s *Server) searchHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Access-Control-Allow-Origin", "*")
	ctx := r.Context()

	log.Trace().Msg("starts searchHandler")

	// in/out dates from query params
	inDate, outDate := r.URL.Query().Get("inDate"), r.URL.Query().Get("outDate")
	if inDate == "" || outDate == "" {
		http.Error(w, "Please specify inDate/outDate params", http.StatusBadRequest)
		return
	}

	if !validStay(inDate, outDate) {
		http.Error(w, "Choose valid dates with check-out after check-in (maximum 365 nights).", http.StatusBadRequest)
		return
	}
	rooms := 1
	if number := r.URL.Query().Get("number"); number != "" {
		var err error
		rooms, err = strconv.Atoi(number)
		if err != nil || rooms < 1 || rooms > 1000 {
			http.Error(w, "Choose between 1 and 1000 rooms.", http.StatusBadRequest)
			return
		}
	}
	// lan/lon from query params
	sLat, sLon := r.URL.Query().Get("lat"), r.URL.Query().Get("lon")
	if sLat == "" || sLon == "" {
		http.Error(w, "Please specify location params", http.StatusBadRequest)
		return
	}

	Lat, _ := strconv.ParseFloat(sLat, 32)
	lat := float32(Lat)
	Lon, _ := strconv.ParseFloat(sLon, 32)
	lon := float32(Lon)

	log.Trace().Msg("starts searchHandler querying downstream")

	log.Trace().Msgf("SEARCH [lat: %v, lon: %v, inDate: %v, outDate: %v", lat, lon, inDate, outDate)
	// search for best hotels
	searchResp, err := s.searchClient.Nearby(ctx, &search.NearbyRequest{
		Lat:     lat,
		Lon:     lon,
		InDate:  inDate,
		OutDate: outDate,
	})
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}

	log.Trace().Msg("SearchHandler gets searchResp")
	//for _, hid := range searchResp.HotelIds {
	//	log.Trace().Msgf("Search Handler hotelId = %s", hid)
	//}

	// grab locale from query params or default to en
	locale := r.URL.Query().Get("locale")
	if locale == "" {
		locale = "en"
	}

	reservationResp, err := s.reservationClient.CheckAvailability(ctx, &reservation.Request{
		CustomerName: "",
		HotelId:      searchResp.HotelIds,
		InDate:       inDate,
		OutDate:      outDate,
		RoomNumber:   int32(rooms),
	})
	if err != nil {
		log.Error().Msg("SearchHandler CheckAvailability failed")
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}

	log.Trace().Msgf("searchHandler gets reserveResp")
	log.Trace().Msgf("searchHandler gets reserveResp.HotelId = %s", reservationResp.HotelId)

	// hotel profiles
	profileResp, err := s.profileClient.GetProfiles(ctx, &profile.Request{
		HotelIds: reservationResp.HotelId,
		Locale:   locale,
	})
	if err != nil {
		log.Error().Msg("SearchHandler GetProfiles failed")
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}

	log.Trace().Msg("searchHandler gets profileResp")

	writeJSON(w, geoJSONResponse(profileResp.Hotels))
}

func (s *Server) recommendHandler(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Access-Control-Allow-Origin", "*")
	ctx := r.Context()

	sLat, sLon := r.URL.Query().Get("lat"), r.URL.Query().Get("lon")
	if sLat == "" || sLon == "" {
		http.Error(w, "Please specify location params", http.StatusBadRequest)
		return
	}
	Lat, _ := strconv.ParseFloat(sLat, 64)
	lat := float64(Lat)
	Lon, _ := strconv.ParseFloat(sLon, 64)
	lon := float64(Lon)

	require := r.URL.Query().Get("require")
	if require != "dis" && require != "rate" && require != "price" {
		http.Error(w, "Please specify require params", http.StatusBadRequest)
		return
	}

	// recommend hotels
	recResp, err := s.recommendationClient.GetRecommendations(ctx, &recommendation.Request{
		Require: require,
		Lat:     float64(lat),
		Lon:     float64(lon),
	})
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}

	// grab locale from query params or default to en
	locale := r.URL.Query().Get("locale")
	if locale == "" {
		locale = "en"
	}

	// hotel profiles
	profileResp, err := s.profileClient.GetProfiles(ctx, &profile.Request{
		HotelIds: recResp.HotelIds,
		Locale:   locale,
	})
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}

	writeJSON(w, geoJSONResponse(profileResp.Hotels))
}

// authenticate accepts both benchmark query parameters and browser POST forms.
func (s *Server) authenticate(w http.ResponseWriter, r *http.Request) bool {
	username, password := r.FormValue("username"), r.FormValue("password")
	if username == "" || password == "" {
		http.Error(w, "Please sign in to continue.", http.StatusUnauthorized)
		return false
	}
	result, err := s.userClient.CheckUser(r.Context(), &user.Request{Username: username, Password: password})
	if err != nil {
		http.Error(w, "Unable to check credentials. Please try again.", http.StatusBadGateway)
		return false
	}
	if !result.Correct {
		http.Error(w, "Incorrect username or password.", http.StatusUnauthorized)
		return false
	}
	return true
}

func writeJSON(w http.ResponseWriter, data interface{}) {
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(data)
}

func (s *Server) reviewHandler(w http.ResponseWriter, r *http.Request) {
	if !s.authenticate(w, r) {
		return
	}
	hotelID := r.FormValue("hotelId")
	if hotelID == "" {
		http.Error(w, "Please select a hotel.", http.StatusBadRequest)
		return
	}
	result, err := s.reviewClient.GetReviews(r.Context(), &review.Request{HotelId: hotelID})
	if err != nil {
		http.Error(w, "Unable to load reviews. Please try again.", http.StatusBadGateway)
		return
	}
	// Return an empty array rather than null when a hotel has no reviews.
	reviews := result.Reviews
	if reviews == nil {
		reviews = []*review.ReviewComm{}
	}
	writeJSON(w, map[string]interface{}{"message": fmt.Sprintf("Have reviews = %d", len(reviews)), "reviews": reviews})
}

func (s *Server) restaurantHandler(w http.ResponseWriter, r *http.Request) {
	s.attractionHandler(w, r, "restaurants")
}

func (s *Server) museumHandler(w http.ResponseWriter, r *http.Request) {
	s.attractionHandler(w, r, "museums")
}

func (s *Server) cinemaHandler(w http.ResponseWriter, r *http.Request) {
	s.attractionHandler(w, r, "cinemas")
}

func (s *Server) attractionHandler(w http.ResponseWriter, r *http.Request, kind string) {
	if !s.authenticate(w, r) {
		return
	}
	hotelID := r.FormValue("hotelId")
	if hotelID == "" {
		http.Error(w, "Please select a hotel.", http.StatusBadRequest)
		return
	}
	request := &attractions.Request{HotelId: hotelID}
	var result *attractions.Result
	var err error
	switch kind {
	case "restaurants":
		result, err = s.attractionsClient.NearbyRest(r.Context(), request)
	case "museums":
		result, err = s.attractionsClient.NearbyMus(r.Context(), request)
	case "cinemas":
		result, err = s.attractionsClient.NearbyCinema(r.Context(), request)
	}
	if err != nil {
		http.Error(w, "Unable to load nearby places. Please try again.", http.StatusBadGateway)
		return
	}
	ids := result.AttractionIds
	if ids == nil {
		ids = []string{}
	}
	writeJSON(w, map[string]interface{}{"message": fmt.Sprintf("Have %s = %d", kind, len(ids)), "attractionIds": ids})
}

func (s *Server) userHandler(w http.ResponseWriter, r *http.Request) {
	if !s.authenticate(w, r) {
		return
	}
	writeJSON(w, map[string]interface{}{"message": "Login successfully!", "success": true})
}

func (s *Server) reservationHandler(w http.ResponseWriter, r *http.Request) {
	inDate, outDate := r.FormValue("inDate"), r.FormValue("outDate")
	if !validStay(inDate, outDate) {
		http.Error(w, "Choose valid dates with check-out after check-in (maximum 365 nights).", http.StatusBadRequest)
		return
	}
	hotelID, customerName := r.FormValue("hotelId"), r.FormValue("customerName")
	if hotelID == "" || customerName == "" {
		http.Error(w, "Please provide a hotel and guest name.", http.StatusBadRequest)
		return
	}
	rooms, err := strconv.Atoi(r.FormValue("number"))
	if err != nil || rooms < 1 || rooms > 1000 {
		http.Error(w, "Choose between 1 and 1000 rooms.", http.StatusBadRequest)
		return
	}
	if !s.authenticate(w, r) {
		return
	}
	result, err := s.reservationClient.MakeReservation(r.Context(), &reservation.Request{
		CustomerName: customerName, HotelId: []string{hotelID}, InDate: inDate, OutDate: outDate, RoomNumber: int32(rooms),
	})
	if err != nil {
		http.Error(w, "Unable to confirm your booking. Please check availability before trying again.", http.StatusBadGateway)
		return
	}
	if len(result.HotelId) == 0 {
		http.Error(w, "Not enough rooms are available for these dates.", http.StatusConflict)
		return
	}
	writeJSON(w, map[string]interface{}{"message": "Reserve successfully!", "success": true, "hotelId": hotelID, "inDate": inDate, "outDate": outDate, "number": rooms})
}

func validStay(inDate, outDate string) bool {
	in, err := time.Parse("2006-01-02", inDate)
	if err != nil {
		return false
	}
	out, err := time.Parse("2006-01-02", outDate)
	return err == nil && out.After(in) && out.Sub(in) <= 365*24*time.Hour
}

// geoJSONResponse supplies map geometry and hotel details to browser clients.
func geoJSONResponse(hs []*profile.Hotel) map[string]interface{} {
	fs := []interface{}{}

	for _, h := range hs {
		fs = append(fs, map[string]interface{}{
			"type": "Feature",
			"id":   h.Id,
			"properties": map[string]interface{}{
				"name":         h.Name,
				"phone_number": h.PhoneNumber,
				"description":  h.Description,
				"address":      h.Address,
			},
			"geometry": map[string]interface{}{
				"type": "Point",
				"coordinates": []float32{
					h.Address.Lon,
					h.Address.Lat,
				},
			},
		})
	}

	return map[string]interface{}{
		"type":     "FeatureCollection",
		"features": fs,
	}
}
