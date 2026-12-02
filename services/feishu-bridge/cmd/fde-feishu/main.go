package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"github.com/chenhg5/cc-connect/core"
	"github.com/chenhg5/cc-connect/platform/feishu"
)

type bridgeConfig struct {
	Enabled   bool   `json:"enabled"`
	AppID     string `json:"app_id"`
	AppSecret string `json:"app_secret"`
	AllowFrom string `json:"allow_from"`
	AllowChat string `json:"allow_chat"`
	RelayKey  string `json:"relay_key"`
}

func (c bridgeConfig) platformOptions(dir string) (map[string]any, error) {
	if c.AppID == "" || c.AppSecret == "" || c.AllowFrom == "" || c.AllowChat == "" || c.RelayKey == "" {
		return nil, errors.New("app identity and explicit group/user scope are required")
	}
	return map[string]any{
		"app_id": c.AppID, "app_secret": c.AppSecret,
		"allow_from": c.AllowFrom, "allow_chat": c.AllowChat,
		"group_only": true, "require_mention": true, "enable_feishu_card": false,
		"fde_product_network": true,
		"fde_intake_url":      "http://fde-feishu-intake:8000/internal/feishu/messages",
		"fde_relay_id":        "fde-pilot",
		"fde_relay_key":       c.RelayKey,
		"fde_spool_dir":       filepath.Join(dir, "spool"),
	}, nil
}

func loadPlatform(data []byte, stateDir string) (core.Platform, error) {
	var config bridgeConfig
	if err := json.Unmarshal(data, &config); err != nil {
		return nil, errors.New("invalid bridge runtime configuration")
	}
	if !config.Enabled {
		return nil, nil
	}
	opts, err := config.platformOptions(stateDir)
	if err != nil {
		return nil, err
	}
	return feishu.New(opts)
}

func run(ctx context.Context, configPath, stateDir string) {
	var active core.Platform
	var previous []byte

	stop := func() {
		if active != nil {
			if err := active.Stop(); err != nil {
				slog.Warn("Feishu transport stop failed")
			}
			active = nil
		}
	}
	defer stop()

	ticker := time.NewTicker(3 * time.Second)
	defer ticker.Stop()
	for {
		data, err := os.ReadFile(configPath)
		if err != nil {
			slog.Warn("Feishu runtime configuration unavailable")
		} else if !bytes.Equal(data, previous) {
			previous = data
			stop()
			next, err := loadPlatform(data, stateDir)
			if err != nil {
				slog.Error("Feishu bridge configuration rejected")
			} else if next != nil {
				// The platform forwards signed FDE commands itself. Ordinary chat
				// does not launch a coding agent in this transport container.
				if err = next.Start(func(core.Platform, *core.Message) {}); err != nil {
					_ = next.Stop()
					slog.Error("Feishu bridge start failed")
				} else {
					active = next
					slog.Info("Feishu transport started")
				}
			}
		}

		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func main() {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	run(ctx, "/etc/fde/feishu-bridge/runtime.json", "/var/lib/fde-feishu-bridge")
}
