//go:build desktop

package main

import _ "embed"

//go:embed desktop/xagent-desktop
var embeddedDesktop []byte

func init() { desktopBinary = embeddedDesktop }
