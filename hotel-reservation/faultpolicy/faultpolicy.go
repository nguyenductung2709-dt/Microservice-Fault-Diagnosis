// Package faultpolicy reads short-lived experiment policies from local files.
//
// The testbed injects reversible faults by writing a small JSON policy into a
// service container. Without a policy file nothing changes. A policy names its
// owner token and expires on its own, so an interrupted experiment cannot leave
// a fault behind. Files are read at most once per refresh interval.
package faultpolicy

import (
	"encoding/json"
	"math"
	"os"
	"sync"
	"time"
)

type policy struct {
	Token       string  `json:"token"`
	Value       float64 `json:"value"`
	ExpiresUnix float64 `json:"expires_unix"`
}

// File is a policy file whose active value is cached between reads.
type File struct {
	path    string
	max     float64
	refresh time.Duration

	mu      sync.Mutex
	checked time.Time
	value   float64
	expires time.Time
}

// New returns a policy file reader whose values are clamped to [0, max].
func New(path string, max float64) *File {
	return &File{path: path, max: max, refresh: time.Second}
}

// Value returns the active policy value at now, or 0 when there is no valid, unexpired policy.
func (f *File) Value(now time.Time) float64 {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.checked.IsZero() || now.Sub(f.checked) >= f.refresh || now.Before(f.checked) {
		f.value, f.expires = f.read()
		f.checked = now
	}
	if f.value == 0 || !now.Before(f.expires) {
		return 0
	}
	return f.value
}

func (f *File) read() (float64, time.Time) {
	raw, err := os.ReadFile(f.path)
	if err != nil {
		return 0, time.Time{}
	}
	var p policy
	if json.Unmarshal(raw, &p) != nil || p.Token == "" || math.IsNaN(p.Value) || math.IsInf(p.Value, 0) ||
		math.IsNaN(p.ExpiresUnix) || math.IsInf(p.ExpiresUnix, 0) || p.Value <= 0 {
		return 0, time.Time{}
	}
	seconds, fraction := math.Modf(p.ExpiresUnix)
	return math.Min(p.Value, f.max), time.Unix(int64(seconds), int64(fraction*1e9))
}
