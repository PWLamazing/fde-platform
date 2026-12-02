package feishu

import (
	"sync/atomic"
	"testing"
	"time"

	"github.com/chenhg5/cc-connect/core"
	callback "github.com/larksuite/oapi-sdk-go/v3/event/dispatcher/callback"
)

// Disabled card rendering must also disable callbacks from previously sent cards.
// A handler spy proves that no command, permission or navigation reaches core.
func TestFDECardActionsDisabledRejectAll(t *testing.T) {
	tests := []struct {
		name   string
		action *callback.CallBackAction
	}{
		{"navigation", &callback.CallBackAction{Value: map[string]any{"action": "nav:/help"}}},
		{"mode", &callback.CallBackAction{Value: map[string]any{"action": "act:/mode auto"}}},
		{"restart", &callback.CallBackAction{Value: map[string]any{"action": "act:/restart"}}},
		{"upgrade", &callback.CallBackAction{Value: map[string]any{"action": "act:/upgrade"}}},
		{"legacy_command", &callback.CallBackAction{Value: map[string]any{"action": "cmd:/mode auto"}}},
		{"permission_allow", &callback.CallBackAction{Value: map[string]any{"action": "perm:allow"}}},
		{"permission_allow_all", &callback.CallBackAction{Value: map[string]any{"action": "perm:allow_all"}}},
		{"question", &callback.CallBackAction{Value: map[string]any{"action": "askq:answer"}}},
		{"option_fallback", &callback.CallBackAction{Option: "act:/mode auto"}},
		{"form_fallback", &callback.CallBackAction{Name: "delete_mode_cancel"}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			platform, err := New(map[string]any{
				"app_id": "cli_fde_policy_test", "app_secret": "test-only",
				"enable_feishu_card": false, "allow_from": "ou_allowed", "allow_chat": "oc_allowed",
				"group_only": true,
			})
			if err != nil {
				t.Fatal(err)
			}
			p := platform.(*Platform)
			p.userNameCache.Store("ou_allowed", "Test User")
			p.chatNameCache.Store("oc_allowed", "Test Group")
			var calls atomic.Int32
			p.handler = func(core.Platform, *core.Message) { calls.Add(1) }
			p.cardNavHandler = func(string, string) *core.Card {
				calls.Add(1)
				return core.NewCard().Markdown("should never be rendered").Build()
			}
			response, err := p.onCardAction(&callback.CardActionTriggerEvent{
				Event: &callback.CardActionTriggerRequest{
					Operator: &callback.Operator{OpenID: "ou_allowed"},
					Context:  &callback.Context{OpenChatID: "oc_allowed", OpenMessageID: "om_old_card"},
					Action:   tt.action,
				},
			})
			if err != nil {
				t.Fatal(err)
			}
			// Legacy commands dispatch asynchronously in the vulnerable version.
			time.Sleep(20 * time.Millisecond)
			if response != nil || calls.Load() != 0 {
				t.Fatalf("disabled card action reached a handler: calls=%d response=%v", calls.Load(), response != nil)
			}
		})
	}
}
