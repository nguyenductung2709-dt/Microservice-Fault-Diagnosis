package faultpolicy

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func write(t *testing.T, path, body string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestMissingOrInvalidPolicyHasNoEffect(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "policy.json")
	now := time.Unix(1000, 0)
	if v := New(path, 10).Value(now); v != 0 {
		t.Fatalf("missing file: got %v", v)
	}
	for _, body := range []string{"not json", `{"value":3,"expires_unix":2000}`, `{"token":"t","value":-1,"expires_unix":2000}`} {
		write(t, path, body)
		if v := New(path, 10).Value(now); v != 0 {
			t.Fatalf("%s: got %v", body, v)
		}
	}
}

func TestActivePolicyIsClampedAndExpires(t *testing.T) {
	path := filepath.Join(t.TempDir(), "policy.json")
	write(t, path, `{"token":"t","value":50,"expires_unix":1010.5}`)
	f := New(path, 20)
	if v := f.Value(time.Unix(1000, 0)); v != 20 {
		t.Fatalf("clamp: got %v", v)
	}
	if v := f.Value(time.Unix(1011, 0)); v != 0 {
		t.Fatalf("expired: got %v", v)
	}
}

func TestReadsAreCachedForTheRefreshInterval(t *testing.T) {
	path := filepath.Join(t.TempDir(), "policy.json")
	write(t, path, `{"token":"t","value":4,"expires_unix":5000}`)
	f := New(path, 10)
	start := time.Unix(1000, 0)
	if v := f.Value(start); v != 4 {
		t.Fatalf("first read: got %v", v)
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if v := f.Value(start.Add(500 * time.Millisecond)); v != 4 {
		t.Fatalf("cached read: got %v", v)
	}
	if v := f.Value(start.Add(1100 * time.Millisecond)); v != 0 {
		t.Fatalf("after refresh: got %v", v)
	}
}
