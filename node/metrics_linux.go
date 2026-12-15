package main

import (
	"bufio"
	"fmt"
	"os"
)

func platformMetrics(m object) {
	if data, err := os.ReadFile("/proc/loadavg"); err == nil {
		var load float64
		if _, err := fmt.Sscan(string(data), &load); err == nil {
			m["load"] = load
		}
	}
	if f, err := os.Open("/proc/meminfo"); err == nil {
		defer f.Close()
		var total, avail int64
		s := bufio.NewScanner(f)
		for s.Scan() {
			var k string
			var v int64
			fmt.Sscan(s.Text(), &k, &v)
			switch k {
			case "MemTotal:":
				total = v
			case "MemAvailable:":
				avail = v
			}
		}
		if total > 0 && avail > 0 {
			m["memory_pct"] = 100 - 100*avail/total
			m["memory_mib"] = total / 1024
		}
	}
}
