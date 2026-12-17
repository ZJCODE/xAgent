package main

import "testing"

func TestDesktopPolicy(t *testing.T) {
	for _, mode := range []string{"observer", "operator", "full"} {
		for _, cap := range capabilities(mode) {
			if cap["name"] == "computer.step" {
				t.Fatal("normal nodes must not advertise desktop control")
			}
		}
	}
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
