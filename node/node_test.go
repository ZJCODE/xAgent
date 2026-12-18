package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestLocalPolicy(t *testing.T) {
	t.Chdir(t.TempDir())
	n := newNode(config{Mode: "observer"})
	call := func(name, params string) (object, error) {
		return n.execute(command{Capability: name, Params: json.RawMessage(params)})
	}
	if caps := capabilities(n.config.Mode); caps == nil || len(caps) != 0 {
		t.Fatal(caps)
	}
	if _, err := call("filesystem", `{"action":"list","path":"."}`); err == nil {
		t.Fatal("observer listed files")
	}
	n.config.Mode = "operator"
	if _, err := call("shell", `{"action":"exec","command":"true"}`); err == nil {
		t.Fatal("operator started shell")
	}
	if _, err := call("filesystem", `{"action":"write","path":"note","content":"hello"}`); err != nil {
		t.Fatal(err)
	}
	data, err := call("filesystem", `{"action":"read","path":"note"}`)
	if err != nil || data["content"] != "hello" {
		t.Fatal(data, err)
	}
	if _, err := call("filesystem", `{"action":"write","path":"note","content":"overwritten"}`); err == nil {
		t.Fatal("overwritten")
	}
	if err := os.Symlink("/etc", "outside"); err != nil {
		t.Fatal(err)
	}
	for _, p := range []string{`{"action":"read","path":"../note"}`, `{"action":"read","path":"outside/passwd"}`, `{"action":"read","path":null}`, `{"action":"read","path":"/etc/passwd"}`, `{"action":"read","path":"note","extra":true}`} {
		if _, err := call("filesystem", p); err == nil {
			t.Fatal("accepted", p)
		}
	}

	if caps := capabilities(n.config.Mode); len(caps) != 1 || caps[0]["name"] != "filesystem" {
		t.Fatal(caps)
	}
	n.config.Mode = "full"
	if _, err := call("filesystem", `{"action":"read","path":"note"}`); err == nil {
		t.Fatal("full exposed filesystem")
	}
	for _, p := range []string{`{"action":"read","path":"note"}`, `{"action":"exec","command":"true","async":"true"}`, `{"command":"true"}`} {
		if _, err := call("shell", p); err == nil {
			t.Fatal(p)
		}
	}
}

func TestJobs(t *testing.T) {
	t.Chdir(t.TempDir())
	n := newNode(config{Mode: "full"})
	result, err := n.start("printf hello; exit 7", "sync", time.Second)
	if err != nil || result["output"] != "hello" || result["exit_code"] != 7 || result["state"] != "failed" {
		t.Fatal(result, err)
	}
	if len(n.jobs) != 0 || len(n.events) != 0 {
		t.Fatal("quick command registered a job")
	}
	result, err = n.start("sleep 30", "async", time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	id := result["job_id"].(string)
	if _, err = n.lookup(id, true); err != nil {
		t.Fatal(err)
	}
	select {
	case <-n.events:
		result, err = n.lookup(id, false)
		if err != nil || result["state"] != "cancelled" {
			t.Fatal(result, err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("job did not stop")
	}
	j := &job{}
	j.Write([]byte(strings.Repeat("\x00", 100000)))
	data, err := json.Marshal(j.snapshot())
	if err != nil || len(data) > 64000 || !j.truncated {
		t.Fatal("output not bounded")
	}
}

func TestConfig(t *testing.T) {
	for _, u := range []string{"ws://example.com", "wss://user@example.com", "file:///tmp", "ws://localhost.evil.org", "wss://agent/?secret"} {
		if (config{URL: u, Mode: "observer"}).validate() == nil {
			t.Fatal(u)
		}
	}
	for _, u := range []string{"ws://127.0.0.1:8010", "wss://agent.example.org/path"} {
		if err := (config{URL: u, Mode: "full"}).validate(); err != nil {
			t.Fatal(err)
		}
	}
}

// The integration harness supplies a temporary Agent and starts the client
// without requiring root or installing a systemd unit on the test host.
func TestAgentSession(t *testing.T) {
	endpoint := os.Getenv("XAGENT_TEST_NODE_URL")
	if endpoint == "" {
		t.Skip("run via tests.test_linux_node")
	}
	if !strings.HasPrefix(endpoint, "ws://127.0.0.1:") {
		t.Fatal("expected loopback test server")
	}
	c := config{URL: endpoint, ID: "linux-test", Mode: "full", Token: os.Getenv("XAGENT_TEST_NODE_CODE")}
	c, err := c.pair()
	if err != nil {
		t.Fatal(err)
	}
	n := newNode(c)
	for range 2 {
		ws, err := c.connect()
		if err != nil {
			t.Fatal(err)
		}
		n.session(ws)
	}
}

func TestPingWhileCommandBlocked(t *testing.T) {
	ping := make(chan struct{}, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		up := websocket.Upgrader{}
		ws, err := up.Upgrade(w, r, nil)
		if err != nil {
			t.Error(err)
			return
		}
		defer ws.Close()
		ws.SetPingHandler(func(string) error {
			select {
			case ping <- struct{}{}:
			default:
			}
			return nil
		})
		ws.ReadMessage()
	}))
	defer server.Close()
	ws, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(server.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer ws.Close()
	done := make(chan struct{})
	defer close(done)
	go keepAlive(ws, done, 10*time.Millisecond)
	// Simulate a blocked data writer through multiple heartbeat intervals.
	for range 3 {
		select {
		case <-ping:
		case <-time.After(2 * time.Second):
			t.Fatal("missing heartbeat")
		}
	}
}
