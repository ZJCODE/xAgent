package main

import (
	"encoding/json"
	"errors"
	"runtime"
	"strings"
	"syscall"
	"time"
)

func metrics() object {
	m := object{"cpus": runtime.NumCPU()}
	platformMetrics(m)
	var stat syscall.Statfs_t
	if syscall.Statfs("/", &stat) == nil && stat.Blocks > 0 {
		m["disk_pct"] = 100 - 100*stat.Bfree/stat.Blocks
	}
	return m
}

func capabilities() []object {
	jobAction := func(action string) object {
		return object{
			"properties": object{"action": object{"const": action}, "job_id": object{"type": "string", "minLength": 1}},
			"required":   []string{"action", "job_id"}, "additionalProperties": false,
		}
	}
	execute := object{
		"properties": object{
			"action":  object{"const": "exec"},
			"command": object{"type": "string", "minLength": 1},
			"attachments": object{
				"type": "array", "minItems": 1, "uniqueItems": true,
				"items":       object{"type": "string", "minLength": 1},
				"description": "Regular files relative to the workspace or absolute paths. No globs or .. components.",
			},
		},
		"required":             []string{"action"},
		"anyOf":                []object{{"required": []string{"command"}}, {"required": []string{"attachments"}}},
		"additionalProperties": false,
	}
	return []object{{
		"name":        "shell",
		"description": "Execute /bin/sh in the workspace. After 2s the same process continues in background (1h limit). Use status or cancel with job_id, never rerun. Combined output limited to 8192 bytes. Use exec with command and/or attachments. Files upload after exit 0. Omit command for existing files.",
		"parameters":  object{"type": "object", "oneOf": []object{execute, jobAction("status"), jobAction("cancel")}},
	}}
}

func (n *node) execute(cmd command) (object, error) {
	if cmd.Capability != "shell" {
		return nil, errors.New("unsupported capability")
	}
	var p object
	if json.Unmarshal(cmd.Params, &p) != nil {
		return nil, errors.New("expected object")
	}
	action, _ := p["action"].(string)
	switch action {
	case "exec":
		var paths []string
		if raw, ok := p["attachments"]; ok {
			var err error
			paths, err = n.media.paths(raw)
			if err != nil {
				return nil, err
			}
			delete(p, "attachments")
		}
		command, ok := p["command"].(string)
		if _, present := p["command"]; present {
			if !ok || strings.TrimSpace(command) == "" {
				return nil, errors.New("invalid command")
			}
			delete(p, "command")
		}
		if len(p) != 1 || (command == "" && len(paths) == 0) {
			return nil, errors.New("exec expects command and/or attachments")
		}
		return n.start(command, cmd.ID, 2*time.Second, paths...)
	case "status", "cancel":
		id, _ := p["job_id"].(string)
		if len(p) != 2 || strings.TrimSpace(id) == "" {
			return nil, errors.New("expected job_id")
		}
		return n.lookup(id, action == "cancel")
	default:
		return nil, errors.New("unsupported action")
	}
}
