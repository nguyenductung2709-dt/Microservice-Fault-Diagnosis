package observability

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/prometheus/client_golang/prometheus"
	dto "github.com/prometheus/client_model/go"
)

func writeCgroupFile(t *testing.T, path, data string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(data), 0600); err != nil {
		t.Fatal(err)
	}
}

func gatherCgroup(t *testing.T, registry *prometheus.Registry) map[string]*dto.MetricFamily {
	t.Helper()
	families, err := registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	result := make(map[string]*dto.MetricFamily)
	for _, family := range families {
		result[family.GetName()] = family
	}
	return result
}

func TestCgroupMetricsUseCurrentMembershipAndKernelUnits(t *testing.T) {
	for _, membership := range []string{"/", "/workload/service"} {
		t.Run(membership, func(t *testing.T) {
			root := t.TempDir()
			mount := filepath.Join(root, "sys")
			directory := filepath.Join(mount, membership)
			if err := os.MkdirAll(directory, 0700); err != nil {
				t.Fatal(err)
			}
			proc := filepath.Join(root, "cgroup")
			writeCgroupFile(t, proc, "0::"+membership+"\n")
			writeCgroupFile(t, filepath.Join(directory, "cpu.stat"), "usage_usec 1500000\nuser_usec 1000000\nnr_periods 8\nnr_throttled 2\nthrottled_usec 25000\n")
			writeCgroupFile(t, filepath.Join(directory, "cpu.max"), "150000 100000\n")
			writeCgroupFile(t, filepath.Join(directory, "memory.current"), "4096\n")
			writeCgroupFile(t, filepath.Join(directory, "memory.max"), "8192\n")
			writeCgroupFile(t, filepath.Join(directory, "memory.events"), "low 0\nhigh 3\nmax 1\noom 2\noom_kill 1\noom_group_kill 0\nunknown_event 999\n")
			registry := prometheus.NewPedanticRegistry()
			registry.MustRegister(newCgroupCollector(proc, mount))
			families := gatherCgroup(t, registry)
			for name, want := range map[string]float64{
				"cgroup_cpu_usage_seconds_total":     1.5,
				"cgroup_cpu_throttled_seconds_total": 0.025,
				"cgroup_cpu_periods_total":           8,
				"cgroup_cpu_throttled_periods_total": 2,
				"cgroup_cpu_limit_cores":             1.5,
				"cgroup_memory_usage_bytes":          4096,
				"cgroup_memory_limit_bytes":          8192,
			} {
				family := families[name]
				if family == nil || len(family.Metric) != 1 {
					t.Fatalf("missing metric %s", name)
				}
				got := family.Metric[0].GetGauge().GetValue()
				if family.GetType() == dto.MetricType_COUNTER {
					got = family.Metric[0].GetCounter().GetValue()
				}
				if got != want {
					t.Errorf("%s=%g, want %g", name, got, want)
				}
			}
			events := families["cgroup_memory_events_total"]
			if events == nil || len(events.Metric) != 6 {
				t.Fatalf("expected six bounded event types: %v", events)
			}
			for _, sample := range events.Metric {
				if sample.Label[0].GetValue() == "oom_kill" && sample.GetCounter().GetValue() != 1 {
					t.Fatal("OOM kill count was not preserved")
				}
			}

			// Unlimited values must not invent a zero resource limit. Samples
			// are read on each scrape rather than frozen at registration time.
			writeCgroupFile(t, filepath.Join(directory, "cpu.max"), "max 100000\n")
			writeCgroupFile(t, filepath.Join(directory, "memory.max"), "max\n")
			writeCgroupFile(t, filepath.Join(directory, "memory.current"), "6144\n")
			families = gatherCgroup(t, registry)
			if families["cgroup_cpu_limit_cores"] != nil || families["cgroup_memory_limit_bytes"] != nil ||
				families["cgroup_memory_usage_bytes"].Metric[0].GetGauge().GetValue() != 6144 {
				t.Fatal("unlimited or changing resource values were handled incorrectly")
			}

			// A partial or malformed cgroup must leave other samples usable.
			writeCgroupFile(t, filepath.Join(directory, "cpu.stat"), "usage_usec invalid\nnr_periods 9\n")
			writeCgroupFile(t, filepath.Join(directory, "memory.current"), "invalid\n")
			families = gatherCgroup(t, registry)
			if families["cgroup_cpu_usage_seconds_total"] != nil || families["cgroup_memory_usage_bytes"] != nil ||
				families["cgroup_cpu_periods_total"].Metric[0].GetCounter().GetValue() != 9 {
				t.Fatal("malformed cgroup values broke collection of valid samples")
			}
			writeCgroupFile(t, proc, "5:memory:"+membership+"\n")
			if got := gatherCgroup(t, registry); len(got) != 0 {
				t.Fatalf("cgroup v1 must not report v2 samples: %v", got)
			}
		})
	}
}

func TestMissingCgroupDoesNotFailScrape(t *testing.T) {
	root := t.TempDir()
	registry := prometheus.NewPedanticRegistry()
	registry.MustRegister(newCgroupCollector(filepath.Join(root, "missing"), root))
	if got := gatherCgroup(t, registry); len(got) != 0 {
		t.Fatalf("missing cgroup reported samples: %v", got)
	}
}
