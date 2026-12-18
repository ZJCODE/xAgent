package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/gorilla/websocket"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestLaunchAgent(t *testing.T) {
	home := t.TempDir() + "/Mac & Test"
	t.Setenv("HOME", home)
	p, err := paths()
	if err != nil {
		t.Fatal(err)
	}
	content := plist(p)
	check := exec.Command("/usr/bin/plutil", "-lint", "-")
	check.Stdin = bytes.NewReader(content)
	if data, err := check.CombinedOutput(); err != nil {
		t.Fatal(err, string(data))
	}
	if !strings.Contains(string(content), "Mac &amp; Test") || !strings.Contains(string(content), "<string>run</string>") || strings.Contains(string(content), "node.json") {
		t.Fatal(string(content))
	}
	if !strings.HasPrefix(p.workspace, home+"/") || !strings.HasPrefix(p.unit, home+"/Library/LaunchAgents/") {
		t.Fatal(p)
	}
}

func TestMacMetrics(t *testing.T) {
	m := object{}
	memoryStats(m, "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 8.\nFile-backed pages: 8.\nAnonymous pages: 32.\nPages wired down: 8.\nPages occupied by compressor: 8.")
	if m["memory_pct"] != int64(75) || m["memory_mib"] != int64(1) {
		t.Fatal(m)
	}
	actual := metrics()
	for _, key := range []string{"load", "cpus", "memory_pct", "disk_pct"} {
		if _, ok := actual[key]; !ok {
			t.Fatalf("missing %s in %v", key, actual)
		}
	}
}

// Exercise an actual downloaded Mach-O under a private HOME. No launchctl,
// screen access, service installation or real device credentials.
func TestUpdateReconnectsCandidate(t *testing.T) {
	image := os.Getenv("XAGENT_COMPUTER_NODE")
	if image == "" {
		t.Skip("needs a built Mac node")
	}
	data, err := os.ReadFile(image)
	if err != nil {
		t.Fatal(err)
	}
	home, err := os.MkdirTemp("/tmp", "xa-")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(home)
	t.Setenv("HOME", home)
	i, err := localInstallation()
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range []string{i.settings, i.binary, i.unit} {
		if err = os.MkdirAll(filepath.Dir(p), 0700); err != nil {
			t.Fatal(err)
		}
	}
	c := config{ID: "mac-" + randomID(), Token: "dvc_test", Mode: "observer"}
	mux := http.NewServeMux()
	base := "/a/test/api/mac-node/" + runtime.GOARCH
	mux.HandleFunc(base+".sha256", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-XAgent-Node-Version", nodeVersion)
		fmt.Fprintf(w, "%x", sha256.Sum256(data))
	})
	mux.HandleFunc(base, func(w http.ResponseWriter, r *http.Request) { w.Write(data) })
	mux.HandleFunc("/a/test/ws/devices/"+c.ID, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer dvc_test" {
			t.Error("incorrect credential")
			return
		}
		up := websocket.Upgrader{}
		ws, err := up.Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer ws.Close()
		var reg struct{ Metadata struct{ Version string } }
		if ws.ReadJSON(&reg) != nil || reg.Metadata.Version != nodeVersion {
			t.Error("wrong registration")
			return
		}
		ws.WriteJSON(object{"type": "node_ready", "device_id": c.ID})
		ws.ReadMessage()
	})
	server := httptest.NewServer(mux)
	defer server.Close()
	c.URL = "ws" + strings.TrimPrefix(server.URL, "http") + "/a/test"
	settings, _ := json.Marshal(c)
	for path, content := range map[string][]byte{i.settings: settings, i.unit: i.definition, i.binary: []byte("original")} {
		if err = os.WriteFile(path, content, 0600); err != nil {
			t.Fatal(err)
		}
	}
	var proc *exec.Cmd
	defer func() {
		if proc != nil && proc.Process != nil {
			proc.Process.Kill()
			proc.Wait()
		}
	}()
	i.restart = func() error {
		if proc != nil {
			return errors.New("unexpected second restart")
		}
		proc = exec.Command(i.binary, "run")
		proc.Stderr = os.Stderr
		return proc.Start()
	}
	if err = i.update(c); err != nil {
		t.Fatal(err)
	}
	if err = i.doctor(c); err != nil {
		t.Fatal(err)
	}
	if err = i.update(c); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(i.settings); !bytes.Equal(got, settings) {
		t.Fatal("credentials modified")
	}
}
