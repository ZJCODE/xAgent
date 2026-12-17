package main

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestDesktopRegistration(t *testing.T) {
	for _, mode := range []string{"observer", "operator", "full"} {
		c := config{Mode: mode}
		for _, token := range []string{"pair_test", "dvc_test"} {
			c.Token = token
			count := 0
			for _, cap := range c.registrationCapabilities() {
				if cap["name"] == "computer.step" {
					count++
				}
			}
			want := 0
			if platform == "mac" && mode == "full" && len(desktopBinary) > 0 {
				want = 1
			}
			if count != want {
				t.Fatalf("mode %s got %d desktop capabilities, want %d", mode, count, want)
			}
		}
	}
}

func TestDesktopExpiry(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	d := desktopSession{workerCtx: ctx, stopWorker: cancel, frame: "observed"}
	d.expireWorker()
	if d.frame == "" {
		t.Fatal("live frame expired")
	}
	cancel()
	d.expireWorker()
	if d.frame != "" || d.validate(desktopAction{Type: "type", Frame: "observed", Text: "test"}) == nil {
		t.Fatal("expired frame accepted")
	}
}

func TestDesktopHelper(t *testing.T) {
	if len(desktopBinary) == 0 {
		t.Skip("requires embedded helper")
	}
	dir := t.TempDir()
	path, err := desktopHelper(dir)
	if err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm() != 0700 || info.Size() != int64(len(desktopBinary)) {
		t.Fatal("invalid helper")
	}
	if err = os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if err = os.Symlink(filepath.Join(dir, "unrelated"), path); err != nil {
		t.Fatal(err)
	}
	if _, err = desktopHelper(dir); err == nil {
		t.Fatal("followed symlink")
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
