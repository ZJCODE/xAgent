package main

import (
	"context"
	"encoding/json"
	"github.com/gorilla/websocket"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestDesktopRegistration(t *testing.T) {
	for _, mode := range []string{"observer", "operator", "full"} {
		c := config{Mode: mode, DesktopAllowed: true}
		for _, token := range []string{"pair_test", "dvc_test"} {
			c.Token = token
			count := 0
			for _, cap := range c.registrationCapabilities() {
				if cap["name"] == "computer.step" {
					count++
				}
			}
			want := 0
			if platform == "mac" && mode == "full" && nativeStep != nil {
				want = 1
			}
			if count != want {
				t.Fatalf("mode %s got %d desktop capabilities, want %d", mode, count, want)
			}
		}
	}
}

func TestDesktopExpiry(t *testing.T) {
	d := desktopSession{ctx: context.Background(), frame: "old", expires: time.Now().Add(-time.Second)}
	_, _, err := d.step(config{}, json.RawMessage(`{"type":"type","text":"x","frame_id":"old"}`))
	if err == nil || d.frame != "" {
		t.Fatal("expired frame accepted")
	}
}

func TestOldFullConfigNeedsLocalDesktopConsent(t *testing.T) {
	c := config{Mode: "full"}
	if c.hasManagedDesktop() {
		t.Fatal("legacy config gained unattended access")
	}
}

func TestDesktopPolicy(t *testing.T) {
	d := desktopSession{frame: "current", width: 640, height: 360}
	x, y := 639, 359
	a := desktopAction{Type: "click", Frame: "current", X: &x, Y: &y}
	if err := d.validate(a); err != nil {
		t.Fatal(err)
	}
	x++
	for _, bad := range []desktopAction{
		a, {Type: "click", Frame: "current"}, {Type: "keypress", Frame: "current", Key: "command"},
		{Type: "type", Frame: "current", Text: "hello\n"}, {Type: "type", Frame: "old", Text: "hello"},
		{Type: "shell.exec", Frame: "current"},
	} {
		if d.validate(bad) == nil {
			t.Errorf("accepted %+v", bad)
		}
	}
}

func TestDesktopBatchPreflight(t *testing.T) {
	d := desktopSession{frame: "now", width: 50, height: 50}
	x := 12
	click := desktopAction{Type: "click", X: &x, Y: &x}
	write := desktopAction{Type: "type", Text: "hello"}
	enter := desktopAction{Type: "keypress", Key: "enter"}
	check := func(valid bool, actions ...desktopAction) {
		t.Helper()
		err := d.validate(desktopAction{Type: "batch", Frame: "now", Actions: actions})
		if (err == nil) != valid {
			t.Fatalf("unexpected preflight %v for %+v", err, actions)
		}
	}
	check(true, click, write, enter)
	check(false, enter, click)
	check(false, click, desktopAction{Type: "batch", Actions: []desktopAction{click, write}})
	check(false, click, desktopAction{Type: "screenshot"})
	check(false, click)
	check(false, click, click, click, click, click, click, click)
	check(false, write, desktopAction{Type: "click", X: &x})
	d.target = "demo"
	check(false, click, click)
}

func TestDesktopKeysAreAppIndependent(t *testing.T) {
	for _, target := range []string{"com.apple.calculator", "com.apple.TextEdit", "com.apple.Safari"} {
		d := desktopSession{frame: "observed", target: target}
		for _, key := range []string{"3", "C", "+", "="} {
			if d.validate(desktopAction{Type: "keypress", Frame: "observed", Key: key}) == nil {
				t.Fatalf("%s accepted app-specific key %q", target, key)
			}
		}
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
