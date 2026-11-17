package geo

import (
	"math"
	"testing"
	"time"

	"github.com/hailocab/go-geoindex"
)

func TestRerankSpendsItsBudgetOnComputation(t *testing.T) {
	points := []geoindex.Point{&point{Pid: "1", Plat: 37.78, Plon: -122.41}, &point{Pid: "2", Plat: 37.80, Plon: -122.27}}
	started := time.Now()
	total := rerank(37.77, -122.42, points, 20*time.Millisecond)
	elapsed := time.Since(started)
	if elapsed < 20*time.Millisecond || elapsed > 200*time.Millisecond {
		t.Fatalf("rerank took %v for a 20ms budget", elapsed)
	}
	if total <= 0 || math.IsNaN(total) {
		t.Fatalf("rerank must compute distances, got %v", total)
	}
}

func TestHaversineMatchesKnownDistance(t *testing.T) {
	// San Francisco to Oakland, roughly 13 km.
	if d := haversineKm(37.7749, -122.4194, 37.8044, -122.2712); d < 12 || d > 15 {
		t.Fatalf("unexpected distance %.2f km", d)
	}
}

func TestExtraRankingIsOffWithoutAPolicy(t *testing.T) {
	if v := extraRanking.Value(time.Now()); v != 0 {
		t.Fatalf("extra ranking must be off by default, got %v", v)
	}
}
