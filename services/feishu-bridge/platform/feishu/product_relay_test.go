package feishu

import (
	"encoding/base64"
	"testing"
)

func TestProductRelayEndpointRequiresOptInAndMatchesComposeService(t *testing.T) {
	opts := map[string]any{
		"fde_intake_url": "http://fde-feishu-intake:8000/internal/feishu/messages",
		"fde_relay_id":   "fde-pilot",
		"fde_relay_key":  base64.StdEncoding.EncodeToString(make([]byte, 32)),
		"fde_spool_dir":  t.TempDir(),
	}
	if _, err := newTaskRelay(opts); err == nil {
		t.Fatal("product address must be opted into explicitly")
	}
	opts["fde_product_network"] = true
	if _, err := newTaskRelay(opts); err != nil {
		t.Fatalf("configured product endpoint should be accepted: %v", err)
	}
	opts["fde_intake_url"] = "http://another:8000/internal/feishu/messages"
	if _, err := newTaskRelay(opts); err == nil {
		t.Fatal("unregistered container address must be rejected")
	}
}
