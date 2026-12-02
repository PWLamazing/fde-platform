package feishu

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/chenhg5/cc-connect/core"
	larkevent "github.com/larksuite/oapi-sdk-go/v3/event"
	larkim "github.com/larksuite/oapi-sdk-go/v3/service/im/v1"
)

func intakeEvent() *larkim.P2MessageReceiveV1 {
	ptr := func(s string) *string { return &s }
	return &larkim.P2MessageReceiveV1{EventV2Base: &larkevent.EventV2Base{Header: &larkevent.EventHeader{AppID: "cli_testapp", EventID: "event_000001"}},
		Event: &larkim.P2MessageReceiveV1Data{Sender: &larkim.EventSender{SenderId: &larkim.UserId{OpenId: ptr("ou_person1")}, SenderType: ptr("user")},
			Message: &larkim.EventMessage{MessageId: ptr("om_message1"), ChatId: ptr("oc_group1"), ChatType: ptr("group"), MessageType: ptr("text"),
				Content: ptr(`{"text":"@_user_1 FDE 创建缺陷 测试"}`), CreateTime: ptr(strconv.FormatInt(time.Now().UnixMilli(), 10)),
				Mentions: []*larkim.MentionEvent{{Key: ptr("@_user_1"), Id: &larkim.UserId{OpenId: ptr("ou_bot001")}}}}}}
}

func statusEvent() *larkim.P2MessageReceiveV1 {
	e := intakeEvent()
	content := `{"text":"@_user_1 FDE 查询任务 00000000-0000-4000-8000-000000000001"}`
	e.Event.Message.Content = &content
	return e
}

func cancelEvent() *larkim.P2MessageReceiveV1 {
	e := intakeEvent()
	content := `{"text":"@_user_1 FDE 取消任务 00000000-0000-4000-8000-000000000001"}`
	e.Event.Message.Content = &content
	return e
}

func resultEvent() *larkim.P2MessageReceiveV1 {
	e := intakeEvent()
	content := `{"text":"@_user_1 FDE 任务结果 00000000-0000-4000-8000-000000000001"}`
	e.Event.Message.Content = &content
	return e
}

func postCancelEvent() *larkim.P2MessageReceiveV1 {
	e := intakeEvent()
	content := `{"title":"","content":[[{"tag":"at","user_id":"@_user_1"},{"tag":"text","text":" "}],[{"tag":"code_block","language":"PLAIN_TEXT","text":"FDE 取消任务\n"}],[{"tag":"text","text":"00000000-0000-4000-8000-000000000001"}]]}`
	e.Event.Message.MessageType = func() *string { v := "post"; return &v }()
	e.Event.Message.Content = &content
	return e
}

func testTaskPlatform(t *testing.T) *Platform {
	t.Helper()
	relay := &taskRelay{dir: t.TempDir(), id: "pilot", key: []byte("rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr"), wake: make(chan struct{}, 1)}
	if err := os.Chmod(relay.dir, 0700); err != nil {
		t.Fatal(err)
	}
	return &Platform{appID: "cli_testapp", botOpenID: "ou_bot001", allowFrom: "ou_person1", allowChat: "oc_group1", taskRelay: relay, dedup: &core.MessageDedup{}}
}

func TestTaskCommandNeverDispatchesModelAndSurvivesMemoryDedup(t *testing.T) {
	p := testTaskPlatform(t)
	p.handler = func(core.Platform, *core.Message) { t.Error("task command reached model") }
	event := intakeEvent()
	for i := 0; i < 3; i++ {
		if err := p.onMessage(context.Background(), event); err != nil {
			t.Fatal(err)
		}
	}
	entries, _ := os.ReadDir(p.taskRelay.dir)
	if len(entries) != 1 {
		t.Fatalf("got %d receipts", len(entries))
	}
	var receipt taskSpool
	data, _ := os.ReadFile(filepath.Join(p.taskRelay.dir, entries[0].Name()))
	json.Unmarshal(data, &receipt)
	if receipt.Envelope.SenderOpenID != "ou_person1" || receipt.Envelope.Text != "FDE 创建缺陷 测试" {
		t.Fatalf("unexpected envelope: %+v", receipt.Envelope)
	}
}

func TestNaturalBugReportIsSpooledWithoutModelDispatch(t *testing.T) {
	p := testTaskPlatform(t)
	p.handler = func(core.Platform, *core.Message) { t.Error("natural bug report reached model") }
	e := intakeEvent()
	e.Event.Message.Content = func() *string {
		v := `{"text":"@_user_1 sample项目运行失败，命令 npm test，日志显示断言失败，期望通过"}`
		return &v
	}()
	consumed, err := p.interceptTask(e)
	if !consumed || err != nil {
		t.Fatal(consumed, err)
	}
	entries, _ := os.ReadDir(p.taskRelay.dir)
	if len(entries) != 1 {
		t.Fatalf("got %d receipts", len(entries))
	}
	var receipt taskSpool
	data, _ := os.ReadFile(filepath.Join(p.taskRelay.dir, entries[0].Name()))
	if json.Unmarshal(data, &receipt) != nil || receipt.Operation != "intake" {
		t.Fatalf("unexpected receipt: %+v", receipt)
	}
	if receipt.Envelope.Text != "FDE 创建缺陷 sample项目运行失败，命令 npm test，日志显示断言失败，期望通过" {
		t.Fatalf("unexpected normalized text: %q", receipt.Envelope.Text)
	}
}

func TestShortNaturalBugReportRemainsConversationRouted(t *testing.T) {
	p := testTaskPlatform(t)
	e := intakeEvent()
	e.Event.Message.Content = func() *string { v := `{"text":"@_user_1 sample项目运行失败，先分析"}`; return &v }()
	consumed, err := p.interceptTask(e)
	if consumed || err != nil {
		t.Fatalf("unexpected interception: consumed=%v err=%v", consumed, err)
	}
}

func TestNaturalConversationIsStillModelRouted(t *testing.T) {
	p := testTaskPlatform(t)
	e := intakeEvent()
	e.Event.Message.Content = func() *string { v := `{"text":"@_user_1 你是谁"}`; return &v }()
	consumed, err := p.interceptTask(e)
	if consumed || err != nil {
		t.Fatalf("unexpected interception: consumed=%v err=%v", consumed, err)
	}
}

func TestStatusCommandIsSpooledWithoutModelDispatch(t *testing.T) {
	p := testTaskPlatform(t)
	p.handler = func(core.Platform, *core.Message) { t.Error("status command reached model") }
	consumed, err := p.interceptTask(statusEvent())
	if !consumed || err != nil {
		t.Fatal(consumed, err)
	}
	entries, _ := os.ReadDir(p.taskRelay.dir)
	if len(entries) != 1 {
		t.Fatalf("got %d receipts", len(entries))
	}
	var receipt taskSpool
	data, _ := os.ReadFile(filepath.Join(p.taskRelay.dir, entries[0].Name()))
	if json.Unmarshal(data, &receipt) != nil || receipt.Operation != "status" {
		t.Fatalf("unexpected receipt: %+v", receipt)
	}
}

func TestCancelCommandIsSpooledWithoutModelDispatch(t *testing.T) {
	p := testTaskPlatform(t)
	p.handler = func(core.Platform, *core.Message) { t.Error("cancel command reached model") }
	consumed, err := p.interceptTask(cancelEvent())
	if !consumed || err != nil {
		t.Fatal(consumed, err)
	}
	entries, _ := os.ReadDir(p.taskRelay.dir)
	if len(entries) != 1 {
		t.Fatalf("got %d receipts", len(entries))
	}
	var receipt taskSpool
	data, _ := os.ReadFile(filepath.Join(p.taskRelay.dir, entries[0].Name()))
	if json.Unmarshal(data, &receipt) != nil || receipt.Operation != "cancel" {
		t.Fatalf("unexpected receipt: %+v", receipt)
	}
}

func TestResultCommandIsSpooledWithoutModelDispatch(t *testing.T) {
	p := testTaskPlatform(t)
	p.handler = func(core.Platform, *core.Message) { t.Error("result command reached model") }
	consumed, err := p.interceptTask(resultEvent())
	if !consumed || err != nil {
		t.Fatal(consumed, err)
	}
	entries, _ := os.ReadDir(p.taskRelay.dir)
	if len(entries) != 1 {
		t.Fatalf("got %d receipts", len(entries))
	}
	var receipt taskSpool
	data, _ := os.ReadFile(filepath.Join(p.taskRelay.dir, entries[0].Name()))
	if json.Unmarshal(data, &receipt) != nil || receipt.Operation != "result" {
		t.Fatalf("unexpected receipt: %+v", receipt)
	}
}

func TestPostCancelCommandIsSpooledWithoutModelDispatch(t *testing.T) {
	p := testTaskPlatform(t)
	p.handler = func(core.Platform, *core.Message) { t.Error("task command reached model") }
	consumed, err := p.interceptTask(postCancelEvent())
	if !consumed || err != nil {
		t.Fatal(consumed, err)
	}
	entries, _ := os.ReadDir(p.taskRelay.dir)
	if len(entries) != 1 {
		t.Fatalf("got %d receipts", len(entries))
	}
	var receipt taskSpool
	data, _ := os.ReadFile(filepath.Join(p.taskRelay.dir, entries[0].Name()))
	if json.Unmarshal(data, &receipt) != nil || receipt.Operation != "cancel" || strings.Join(strings.Fields(receipt.Envelope.Text), " ") != "FDE 取消任务 00000000-0000-4000-8000-000000000001" {
		t.Fatalf("unexpected receipt: %+v", receipt)
	}
}

func TestRichPostWithoutLeadingCommandIsNotIntercepted(t *testing.T) {
	e := postCancelEvent()
	content := `{"title":"说明","content":[[{"tag":"text","text":"请处理："}],[{"tag":"code_block","text":"FDE 取消任务\n"}],[{"tag":"text","text":"00000000-0000-4000-8000-000000000001"}]]}`
	e.Event.Message.Content = &content
	p := testTaskPlatform(t)
	consumed, err := p.interceptTask(e)
	if consumed || err != nil {
		t.Fatalf("unexpected interception: consumed=%v err=%v", consumed, err)
	}
}

func TestTaskCommandRequiresTrustedAppGroupHumanMentionAndAllowlist(t *testing.T) {
	for _, kind := range []string{"app", "user", "group", "bot", "mention", "sender", "old", "missing-header", "disabled", "unknown-bot"} {
		t.Run(kind, func(t *testing.T) {
			p := testTaskPlatform(t)
			e := intakeEvent()
			ptr := func(s string) *string { return &s }
			switch kind {
			case "app":
				e.EventV2Base.Header.AppID = "cli_other"
			case "user":
				e.Event.Sender.SenderId.OpenId = ptr("ou_other")
			case "group":
				e.Event.Message.ChatId = ptr("oc_other")
			case "bot":
				e.Event.Sender.SenderId.OpenId = ptr("ou_bot001")
			case "mention":
				e.Event.Message.Mentions = nil
				e.Event.Message.Content = ptr(`{"text":"FDE 创建缺陷 测试"}`)
			case "sender":
				e.Event.Sender.SenderType = ptr("app")
			case "old":
				e.Event.Message.CreateTime = ptr(strconv.FormatInt(time.Now().Add(-16*time.Minute).UnixMilli(), 10))
			case "missing-header":
				e.EventV2Base = nil
			case "disabled":
				p.taskRelay = nil
			case "unknown-bot":
				p.botOpenID = ""
				e.Event.Message.Mentions[0].Name = ptr("Bot")
			}
			p.handler = func(core.Platform, *core.Message) { t.Error("denied task reached model") }
			if consumed, err := p.interceptTask(e); !consumed || err == nil {
				t.Fatalf("consumed=%v err=%v", consumed, err)
			}
		})
	}
}

func TestTaskSpoolRestartNetworkRetryAndStableReplyUUID(t *testing.T) {
	p := testTaskPlatform(t)
	r := p.taskRelay
	consumed, err := p.interceptTask(intakeEvent())
	if !consumed || err != nil {
		t.Fatal(err)
	}
	attempts := 0
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		attempts++
		body, _ := io.ReadAll(req.Body)
		if req.Header.Get("X-FDE-Relay-Signature") != taskSignature(body, r.key, r.id, req.Header.Get("X-FDE-Relay-Time")) {
			t.Error("bad signature")
		}
		if attempts == 1 {
			w.WriteHeader(503)
			return
		}
		fmt.Fprint(w, `{"task_id":"00000000-0000-4000-8000-000000000001","mode":"intake-only","execution_started":false}`)
	}))
	defer server.Close()
	r.endpoint = server.URL
	r.client = server.Client()
	replies := []string{}
	r.reply = func(_ context.Context, s taskSpool, id string) error {
		replies = append(replies, id)
		if len(replies) == 1 {
			return fmt.Errorf("injected unknown send result")
		}
		return nil
	}
	r.drain(context.Background())
	if attempts != 1 || len(replies) != 0 {
		t.Fatal("network failure lost pending state")
	}
	r.drain(context.Background())
	restarted := &taskRelay{dir: r.dir, endpoint: r.endpoint, id: r.id, key: r.key, client: r.client, reply: r.reply}
	restarted.drain(context.Background())
	restarted.drain(context.Background())
	if attempts != 2 || len(replies) != 2 || replies[0] != replies[1] {
		t.Fatalf("attempts=%d UUIDs=%v", attempts, replies)
	}
}

func TestTaskSpoolConflictAndExpiryNeverSubmit(t *testing.T) {
	p := testTaskPlatform(t)
	_, err := p.interceptTask(intakeEvent())
	if err != nil {
		t.Fatal(err)
	}
	entries, _ := os.ReadDir(p.taskRelay.dir)
	path := filepath.Join(p.taskRelay.dir, entries[0].Name())
	data, _ := os.ReadFile(path)
	var record taskSpool
	json.Unmarshal(data, &record)
	changed := record.Envelope
	changed.Text = "FDE 创建缺陷 changed"
	if p.taskRelay.enqueue(changed) == nil {
		t.Fatal("accepted conflicting message")
	}
	record.Envelope.CreatedAtMS = time.Now().Add(-16 * time.Minute).UnixMilli()
	if err = p.taskRelay.save(entries[0].Name(), record); err != nil {
		t.Fatal(err)
	}
	p.taskRelay.drain(context.Background())
	data, _ = os.ReadFile(path)
	json.Unmarshal(data, &record)
	if !record.Done || record.Result != "expired" {
		t.Fatal("stale task not quarantined")
	}
}

func TestTaskTransportSignatureCrossLanguageVector(t *testing.T) {
	got := taskSignature([]byte(`{"test":1}`), []byte("rrrrrrrrrrrrrrrrrrrrrrrrrrrrrrrr"), "pilot", "1793116800")
	if got != "200a184017ea7714c50d63961823bad7ed01f30c44dadf1ebcd38b0452750e89" {
		t.Fatal(got)
	}
	// Fixed independently generated Python HMAC vector; same raw body bytes.
}

func TestTaskFormatRejectionDoesNotMasqueradeAsPermissionDenial(t *testing.T) {
	for _, tc := range []struct {
		status         int
		detail, result string
	}{
		{422, "task-title-size", "invalid-format"},
		{422, "task-description-size", "invalid-format"},
		{422, "invalid-task-text", "invalid-format"},
		{422, "untrusted-server-message-with-private-data", "denied"},
		{403, "route-not-authorized", "denied"},
		{401, "invalid-relay-auth", "denied"},
	} {
		t.Run(tc.detail, func(t *testing.T) {
			p := testTaskPlatform(t)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(tc.status)
				json.NewEncoder(w).Encode(map[string]string{"detail": tc.detail})
			}))
			defer server.Close()
			p.taskRelay.endpoint = server.URL
			p.taskRelay.client = server.Client()
			result, task, err := p.taskRelay.submit(context.Background(), taskEnvelope{})
			if err != nil || result != tc.result || task != "" {
				t.Fatalf("result=%q task=%q err=%v", result, task, err)
			}
		})
	}
}
