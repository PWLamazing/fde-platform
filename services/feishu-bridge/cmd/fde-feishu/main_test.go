package main

import "testing"

func TestBridgeOptionsRequireExplicitScope(t *testing.T) {
	config := bridgeConfig{Enabled: true, AppID: "cli_test", AppSecret: "secret", RelayKey: "key"}
	if _, err := config.platformOptions(t.TempDir()); err == nil {
		t.Fatal("expected empty group/user scope to be denied")
	}
	config.AllowFrom, config.AllowChat = "ou_test", "oc_test"
	opts, err := config.platformOptions(t.TempDir())
	if err != nil || opts["fde_product_network"] != true || opts["group_only"] != true || opts["require_mention"] != true {
		t.Fatal("expected scoped product relay options")
	}
}
