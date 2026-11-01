package observability

import (
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/prometheus/client_golang/prometheus"
)

// cgroupCollector reads the process's own cgroup v2. Docker exposes these files
// read-only inside the container, so no Docker socket or privileged exporter is
// needed. Missing files, unlimited limits, and unsupported hosts omit samples
// rather than failing the application's entire metrics endpoint.
type cgroupCollector struct {
	membership, mount   string
	cpuUsage            *prometheus.Desc
	cpuThrottled        *prometheus.Desc
	cpuPeriods          *prometheus.Desc
	cpuThrottledPeriods *prometheus.Desc
	cpuLimit            *prometheus.Desc
	memoryUsage         *prometheus.Desc
	memoryLimit         *prometheus.Desc
	memoryEvents        *prometheus.Desc
}

func newCgroupCollector(membership, mount string) *cgroupCollector {
	return &cgroupCollector{
		membership:          membership,
		mount:               mount,
		cpuUsage:            prometheus.NewDesc("cgroup_cpu_usage_seconds_total", "Total CPU time used by the process's cgroup.", nil, nil),
		cpuThrottled:        prometheus.NewDesc("cgroup_cpu_throttled_seconds_total", "Total time the process's cgroup was CPU throttled.", nil, nil),
		cpuPeriods:          prometheus.NewDesc("cgroup_cpu_periods_total", "Total CPU enforcement periods for the process's cgroup.", nil, nil),
		cpuThrottledPeriods: prometheus.NewDesc("cgroup_cpu_throttled_periods_total", "Total CPU enforcement periods in which the process's cgroup was throttled.", nil, nil),
		cpuLimit:            prometheus.NewDesc("cgroup_cpu_limit_cores", "CPU quota in cores for the process's cgroup; omitted when unlimited.", nil, nil),
		memoryUsage:         prometheus.NewDesc("cgroup_memory_usage_bytes", "Current memory used by the process's cgroup, including its file cache.", nil, nil),
		memoryLimit:         prometheus.NewDesc("cgroup_memory_limit_bytes", "Memory limit for the process's cgroup; omitted when unlimited.", nil, nil),
		memoryEvents:        prometheus.NewDesc("cgroup_memory_events_total", "Memory pressure and OOM events in the process's cgroup and its descendants.", []string{"event"}, nil),
	}
}

func (c *cgroupCollector) Describe(ch chan<- *prometheus.Desc) {
	for _, desc := range []*prometheus.Desc{c.cpuUsage, c.cpuThrottled, c.cpuPeriods,
		c.cpuThrottledPeriods, c.cpuLimit, c.memoryUsage, c.memoryLimit, c.memoryEvents} {
		ch <- desc
	}
}

func (c *cgroupCollector) Collect(ch chan<- prometheus.Metric) {
	data, err := os.ReadFile(c.membership)
	if err != nil {
		return
	}
	var directory string
	for _, line := range strings.Split(string(data), "\n") {
		if strings.HasPrefix(line, "0::/") {
			directory = filepath.Join(c.mount, strings.TrimPrefix(filepath.Clean(strings.TrimPrefix(line, "0::")), "/"))
			break
		}
	}
	if directory == "" {
		return
	}
	stats := cgroupCounters(filepath.Join(directory, "cpu.stat"))
	for _, measurement := range []struct {
		key     string
		desc    *prometheus.Desc
		divisor float64
	}{
		{"usage_usec", c.cpuUsage, 1e6},
		{"throttled_usec", c.cpuThrottled, 1e6},
		{"nr_periods", c.cpuPeriods, 1},
		{"nr_throttled", c.cpuThrottledPeriods, 1},
	} {
		if value, ok := stats[measurement.key]; ok {
			ch <- prometheus.MustNewConstMetric(measurement.desc, prometheus.CounterValue, float64(value)/measurement.divisor)
		}
	}
	if data, err := os.ReadFile(filepath.Join(directory, "cpu.max")); err == nil {
		fields := strings.Fields(string(data))
		if len(fields) == 2 {
			quota, quotaErr := strconv.ParseUint(fields[0], 10, 64)
			period, periodErr := strconv.ParseUint(fields[1], 10, 64)
			if quotaErr == nil && periodErr == nil && period > 0 {
				ch <- prometheus.MustNewConstMetric(c.cpuLimit, prometheus.GaugeValue, float64(quota)/float64(period))
			}
		}
	}
	for _, measurement := range []struct {
		file string
		desc *prometheus.Desc
	}{{"memory.current", c.memoryUsage}, {"memory.max", c.memoryLimit}} {
		if data, err := os.ReadFile(filepath.Join(directory, measurement.file)); err == nil {
			if value, err := strconv.ParseUint(strings.TrimSpace(string(data)), 10, 64); err == nil {
				ch <- prometheus.MustNewConstMetric(measurement.desc, prometheus.GaugeValue, float64(value))
			}
		}
	}
	events := cgroupCounters(filepath.Join(directory, "memory.events"))
	for _, event := range []string{"low", "high", "max", "oom", "oom_kill", "oom_group_kill"} {
		if value, ok := events[event]; ok {
			ch <- prometheus.MustNewConstMetric(c.memoryEvents, prometheus.CounterValue, float64(value), event)
		}
	}
}

func cgroupCounters(path string) map[string]uint64 {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	values := make(map[string]uint64)
	for _, line := range strings.Split(string(data), "\n") {
		fields := strings.Fields(line)
		if len(fields) != 2 {
			continue
		}
		if value, err := strconv.ParseUint(fields[1], 10, 64); err == nil {
			values[fields[0]] = value
		}
	}
	return values
}
