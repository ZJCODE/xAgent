package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
)

const platform = "linux"
const localCommand = "sudo xagent-node"
const (
	binary    = "/usr/local/bin/xagent-node"
	unit      = "/etc/systemd/system/xagent-node.service"
	directory = "/etc/xagent-node"
	settings  = directory + "/node.json"
)
const service = `[Unit]
Description=xAgent Linux Node
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/xagent-node run
Restart=always
RestartSec=5
DynamicUser=yes
StateDirectory=xagent-node
StateDirectoryMode=0700
WorkingDirectory=/var/lib/xagent-node
LoadCredential=node.json:/etc/xagent-node/node.json
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
CapabilityBoundingSet=
UMask=0077
TasksMax=128
MemoryMax=512M

[Install]
WantedBy=multi-user.target
`

func credentialPath() (string, error) {
	dir := os.Getenv("CREDENTIALS_DIRECTORY")
	if !filepath.IsAbs(dir) {
		return "", errors.New("missing systemd credential directory")
	}
	return filepath.Join(dir, "node.json"), nil
}

func changeMode(mode string) error {
	if os.Geteuid() != 0 {
		return errors.New("sudo required")
	}
	return updateMode(settings, mode, func() error { return manage("restart") })
}

func install() error {
	if os.Geteuid() != 0 {
		return errors.New("install requires Linux and sudo")
	}
	if _, err := os.Stat("/run/systemd/system"); err != nil {
		return errors.New("systemd 247+ required")
	}
	version, err := exec.Command("systemctl", "--version").Output()
	if err != nil {
		return err
	}
	var major int
	if _, err = fmt.Sscanf(string(version), "systemd %d", &major); err != nil || major < 247 {
		return errors.New("systemd 247+ required for LoadCredential")
	}

	c, err := installFiles(settings, binary, unit, []byte(service))
	if err != nil {
		return err
	}
	if err = system("systemctl", "daemon-reload"); err != nil {
		return err
	}
	if err = system("systemctl", "enable", "xagent-node.service"); err != nil {
		return err
	}
	if err = manage("restart"); err != nil {
		return err
	}
	fmt.Println("Installed", c.ID, "mode", c.Mode, "— check xagent-node status")
	return nil
}

func manage(action string) error {
	switch action {
	case "status", "restart":
		return system("systemctl", action, "xagent-node.service")
	case "logs":
		return system("journalctl", "-u", "xagent-node.service", "-n", "100", "--no-pager")
	}
	if os.Geteuid() != 0 {
		return errors.New("sudo required")
	}
	if err := system("systemctl", "disable", "--now", "xagent-node.service"); err != nil {
		return err
	}
	for _, path := range []string{unit, settings, binary} {
		if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	fmt.Println("Remove the paired device in xAgent. Workspace retained in /var/lib/private/xagent-node.")
	return system("systemctl", "daemon-reload")
}

func localInstallation() (installation, error) {
	return installation{settings: settings, binary: binary, unit: unit, socket: "/var/lib/xagent-node/.node.sock", definition: []byte(service), restart: func() error { return manage("restart") }}, nil
}
