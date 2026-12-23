package telemetry

import (
	"bufio"
	"bytes"
	"fmt"
	"os"
	"strconv"
	"strings"
)

// System is the switch's own figures from /proc.
type System struct {
	Uptime    int64     // seconds
	Load      [3]string // 1, 5 and 15 minute load averages as /proc/loadavg writes them
	MemTotal  int64     // bytes
	MemUsed   int64     // bytes: total less available
	MemBuffer int64     // bytes
	CPU       CPUTimes  // cumulative, for CPUPercent between two reads
	Kernel    string    // the kernel release
	Hostname  string
}

// CPUTimes is the cpu line of /proc/stat: all jiffies, and the idle ones (idle and iowait).
type CPUTimes struct{ Total, Idle uint64 }

// CPUPercent is the busy share of the CPU between two reads, 0 when nothing passed.
func CPUPercent(before, after CPUTimes) float64 {
	total, idle := after.Total-before.Total, after.Idle-before.Idle
	if after.Total <= before.Total || idle > total {
		return 0
	}
	return 100 * float64(total-idle) / float64(total)
}

// System reads /proc/uptime, /proc/loadavg, /proc/meminfo, /proc/stat and the kernel's release and host name.
func (r Reader) System() (System, error) {
	var s System
	up := strings.Fields(r.readTrim("proc/uptime"))
	if len(up) == 0 {
		return s, fmt.Errorf("/proc/uptime unreadable")
	}
	secs, err := strconv.ParseFloat(up[0], 64)
	if err != nil {
		return s, fmt.Errorf("/proc/uptime: %q", up[0])
	}
	s.Uptime = int64(secs)
	if load := strings.Fields(r.readTrim("proc/loadavg")); len(load) >= 3 {
		copy(s.Load[:], load)
	}
	mem, err := r.meminfo()
	if err != nil {
		return s, err
	}
	s.MemTotal = mem["MemTotal"]
	avail, ok := mem["MemAvailable"]
	if !ok {
		avail = mem["MemFree"] + mem["Buffers"] + mem["Cached"]
	}
	s.MemUsed = s.MemTotal - avail
	s.MemBuffer = mem["Buffers"]
	if s.CPU, err = r.cpu(); err != nil {
		return s, err
	}
	s.Kernel = r.readTrim("proc/sys/kernel/osrelease")
	s.Hostname = r.readTrim("proc/sys/kernel/hostname")
	return s, nil
}

// meminfo is /proc/meminfo in bytes.
func (r Reader) meminfo() (map[string]int64, error) {
	b, err := os.ReadFile(r.path("proc/meminfo"))
	if err != nil {
		return nil, err
	}
	out := map[string]int64{}
	sc := bufio.NewScanner(bytes.NewReader(b))
	for sc.Scan() {
		f := strings.Fields(sc.Text())
		if len(f) < 2 {
			continue
		}
		n, err := strconv.ParseInt(f[1], 10, 64)
		if err != nil {
			continue
		}
		if len(f) > 2 && f[2] == "kB" {
			n *= 1024
		}
		out[strings.TrimSuffix(f[0], ":")] = n
	}
	if out["MemTotal"] == 0 {
		return nil, fmt.Errorf("/proc/meminfo: no MemTotal")
	}
	return out, nil
}

// cpu reads the first line of /proc/stat: cpu user nice system idle iowait irq softirq steal ...
func (r Reader) cpu() (CPUTimes, error) {
	b, err := os.ReadFile(r.path("proc/stat"))
	if err != nil {
		return CPUTimes{}, err
	}
	line, _, _ := bytes.Cut(b, []byte("\n"))
	f := strings.Fields(string(line))
	if len(f) < 5 || f[0] != "cpu" {
		return CPUTimes{}, fmt.Errorf("/proc/stat: no cpu line")
	}
	var t CPUTimes
	for i, v := range f[1:] {
		n, err := strconv.ParseUint(v, 10, 64)
		if err != nil {
			return CPUTimes{}, fmt.Errorf("/proc/stat: %q", v)
		}
		if i >= 8 { // guest and guest_nice are already in user and nice
			break
		}
		t.Total += n
		if i == 3 || i == 4 {
			t.Idle += n
		}
	}
	return t, nil
}
