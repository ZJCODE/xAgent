package main

import (
	"fmt"
	"os/exec"
	"strings"
)

func platformMetrics(m object) {
	if data, err := exec.Command("/usr/bin/uptime").Output(); err == nil {
		var load float64
		if _, err = fmt.Sscan(dataAfterColon(string(data)), &load); err == nil {
			m["load"] = load
		}
	}
	if data, err := exec.Command("/usr/bin/vm_stat").Output(); err == nil {
		memoryStats(m, string(data))
	}
}

func dataAfterColon(s string) string { return s[strings.LastIndexByte(s, ':')+1:] }

// Approximate application, wired and compressed memory excluding file cache.
func memoryStats(m object, stats string) {
	lines := strings.Split(stats, "\n")
	var page int64
	if _, err := fmt.Sscanf(lines[0], "Mach Virtual Memory Statistics: (page size of %d bytes)", &page); err != nil || page <= 0 {
		return
	}
	pages := map[string]int64{}
	for _, line := range lines[1:] {
		k, v, ok := strings.Cut(line, ":")
		if !ok {
			continue
		}
		var n int64
		if _, err := fmt.Sscan(v, &n); err == nil {
			pages[k] = n
		}
	}
	used := pages["Anonymous pages"] + pages["Pages wired down"] + pages["Pages occupied by compressor"]
	total := used + pages["File-backed pages"] + pages["Pages free"]
	if total > 0 && used > 0 {
		m["memory_pct"] = 100 * used / total
		m["memory_mib"] = total * page / (1024 * 1024)
	}
}
