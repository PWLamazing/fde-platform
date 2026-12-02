package core

import (
	"testing"
	"time"
)

func TestFDEQuietDisplayDropsRepeatedThinkingAndKeepsFinal(t *testing.T) {
	p := &stubPlatformEngine{n: "feishu"}
	e := NewEngine("test", &stubAgent{}, []Platform{p}, "", LangEnglish)
	e.SetDisplayConfig(DisplayCfg{Mode: "quiet", ThinkingMessages: false, ToolMessages: false})
	e.SetReplyFooterEnabled(false)
	e.SetStreamPreviewCfg(StreamPreviewCfg{Enabled: false})
	key := "feishu:oc_display_test:ou_display_test"
	session := e.sessions.GetOrCreateActive(key)
	agentSession := newControllableSession("s-display-test")
	state := &interactiveState{agentSession: agentSession, platform: p, replyCtx: "test-reply"}
	e.interactiveStates[key] = state
	agentSession.events <- Event{Type: EventThinking, Content: "TEST_THINKING_MARKER"}
	agentSession.events <- Event{Type: EventThinking, Content: "TEST_THINKING_MARKER"}
	agentSession.events <- Event{Type: EventToolUse, ToolName: "TEST_TOOL_MARKER", ToolInput: "test-only"}
	agentSession.events <- Event{Type: EventToolResult, ToolResult: "TEST_RESULT_MARKER"}
	agentSession.events <- Event{Type: EventText, Content: "最终答复"}
	agentSession.events <- Event{Type: EventResult, Content: "最终答复", Done: true}
	e.processInteractiveEvents(state, session, e.sessions, key, "m-display-test", time.Now(), nil, nil, state.replyCtx)
	sent := p.getSent()
	if len(sent) != 1 || sent[0] != "最终答复" {
		t.Fatalf("expected only the final reply; got %#v", sent)
	}
}
