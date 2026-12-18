package main

import (
	"encoding/json"
	"encoding/xml"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

const platform = "mac"
const localCommand = "~/.local/bin/xagent-node"
const label = "com.xagent.node"
const launchctl = "/bin/launchctl"

type macPaths struct {
	binary, settings, unit, workspace, log, domain string
}

func paths() (macPaths, error) {
	home, err := os.UserHomeDir()
	if err != nil || !filepath.IsAbs(home) || os.Geteuid() == 0 {
		return macPaths{}, errors.New("run as the signed-in Mac user without sudo")
	}
	dir := filepath.Join(home, "Library", "Application Support", "xAgentNode")
	return macPaths{
		binary:    filepath.Join(home, ".local", "bin", "xagent-node"),
		settings:  filepath.Join(dir, "node.json"),
		unit:      filepath.Join(home, "Library", "LaunchAgents", label+".plist"),
		workspace: filepath.Join(dir, "workspace"),
		log:       filepath.Join(dir, "node.log"),
		domain:    "gui/" + strconv.Itoa(os.Getuid()),
	}, nil
}

func credentialPath() (string, error) {
	p, err := paths()
	return p.settings, err
}

func plist(p macPaths) []byte {
	escape := func(s string) string {
		var b strings.Builder
		xml.EscapeText(&b, []byte(s))
		return b.String()
	}
	return []byte(fmt.Sprintf(`<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>%s</string>
<key>ProgramArguments</key><array><string>%s</string><string>run</string></array>
<key>WorkingDirectory</key><string>%s</string>
<key>StandardErrorPath</key><string>%s</string>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>ThrottleInterval</key><integer>10</integer>
<key>Umask</key><integer>63</integer>
</dict></plist>
`, label, escape(p.binary), escape(p.workspace), escape(p.log)))
}

func (p macPaths) startOrRestart() error {
	target := p.domain + "/" + label
	if exec.Command(launchctl, "print", target).Run() == nil {
		return system(launchctl, "kickstart", "-k", target)
	}
	return system(launchctl, "bootstrap", p.domain, p.unit)
}

func (p macPaths) startWithPermissions(c config) error {
	path := p.settings + ".permissions"
	if c.hasManagedDesktop() {
		if err := atomicWrite(path, []byte(c.ID), 0600); err != nil {
			return err
		}
		fmt.Println("Allow Accessibility and Screen Recording for xagent-node in System Settings. If macOS requires a restart, run ~/.local/bin/xagent-node restart.")
	} else if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
		return err
	}
	if err := p.startOrRestart(); err != nil {
		os.Remove(path)
		return err
	}
	return nil
}

func changeMode(mode string) error {
	p, err := paths()
	if err != nil {
		return err
	}
	return updateMode(p.settings, mode, func() error {
		data, err := os.ReadFile(p.settings)
		if err != nil {
			return err
		}
		var c config
		if err = json.Unmarshal(data, &c); err != nil {
			return err
		}
		return p.startWithPermissions(c)
	})
}

func install() error {
	p, err := paths()
	if err != nil {
		return err
	}
	if err = exec.Command(launchctl, "print", p.domain).Run(); err != nil {
		return errors.New("sign in to the Mac desktop before installing")
	}
	for _, dir := range []string{filepath.Dir(p.unit), p.workspace} {
		if err = os.MkdirAll(dir, 0700); err != nil {
			return err
		}
	}
	c, err := installFiles(p.settings, p.binary, p.unit, plist(p))
	if err != nil {
		return err
	}
	if err = p.startWithPermissions(c); err != nil {
		return fmt.Errorf("paired but LaunchAgent failed to start; check %s and sign out and back in: %w", p.log, err)
	}
	fmt.Println("Installed", c.ID, "mode", c.Mode, "— check ~/.local/bin/xagent-node status")
	return nil
}

func manage(action string) error {
	p, err := paths()
	if err != nil {
		return err
	}
	target := p.domain + "/" + label
	switch action {
	case "status":
		return system(launchctl, "print", target)
	case "logs":
		return system("/usr/bin/tail", "-n", "100", p.log)
	case "restart":
		return system(launchctl, "kickstart", "-k", target)
	}
	current, err := os.Executable()
	if err != nil || current != p.binary {
		return errors.New("uninstall using ~/.local/bin/xagent-node")
	}
	if exec.Command(launchctl, "print", target).Run() == nil {
		if err = system(launchctl, "bootout", target); err != nil {
			return err
		}
	}
	for _, path := range []string{p.unit, p.settings, p.settings + ".permissions", filepath.Join(filepath.Dir(p.settings), "node.sock"), p.binary, filepath.Join(filepath.Dir(p.settings), "xagent-desktop")} {
		if err = os.Remove(path); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	fmt.Println("Remove the device in xAgent. Workspace and logs retained in", filepath.Dir(p.settings))
	return nil
}

func localInstallation() (installation, error) {
	p, err := paths()
	if err != nil {
		return installation{}, err
	}
	return installation{settings: p.settings, binary: p.binary, unit: p.unit, socket: filepath.Join(filepath.Dir(p.settings), "node.sock"), definition: plist(p), restart: p.startOrRestart}, nil
}
