package feishu

// Explicit task commands bypass the model. One worker drains a durable bounded
// spool; receipt and reply UUIDs survive SDK retries and process restarts.
import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/chenhg5/cc-connect/core"
	lark "github.com/larksuite/oapi-sdk-go/v3"
	larkcore "github.com/larksuite/oapi-sdk-go/v3/core"
	larkim "github.com/larksuite/oapi-sdk-go/v3/service/im/v1"
)

type taskEnvelope struct {
	SchemaVersion int    `json:"schema_version"`
	AppID         string `json:"app_id"`
	EventID       string `json:"event_id"`
	MessageID     string `json:"message_id"`
	ChatID        string `json:"chat_id"`
	SenderOpenID  string `json:"sender_open_id"`
	BotOpenID     string `json:"bot_open_id"`
	SenderType    string `json:"sender_type"`
	ChatType      string `json:"chat_type"`
	MessageType   string `json:"message_type"`
	BotMentioned  bool   `json:"bot_mentioned"`
	CreatedAtMS   int64  `json:"created_at_ms"`
	RootID        string `json:"root_id"`
	ThreadID      string `json:"thread_id"`
	Text          string `json:"text"`
}

type taskPostElement struct {
	Tag  string `json:"tag"`
	Text string `json:"text"`
}

type taskPostContent struct {
	Title     string              `json:"title"`
	Content   [][]taskPostElement `json:"content"`
	ContentV2 [][]taskPostElement `json:"content_v2"`
}

// taskCommandText accepts plain text and the rich post form Feishu creates
// when a user pastes a multiline command or code block.  Only a post whose
// first non-empty line starts with an FDE command is eligible for interception;
// other rich posts continue through the normal conversation path.
func taskCommandText(messageType, raw string) (string, bool) {
	if messageType == "text" {
		return raw, true
	}
	if messageType != "post" {
		return "", false
	}
	var post taskPostContent
	if err := json.Unmarshal([]byte(raw), &post); err != nil {
		return "", false
	}
	lines := make([]string, 0, len(post.Content)+1)
	if post.Title != "" {
		lines = append(lines, post.Title)
	}
	content := post.Content
	if len(content) == 0 {
		content = post.ContentV2
	}
	for _, paragraph := range content {
		var line strings.Builder
		for _, elem := range paragraph {
			switch elem.Tag {
			case "text", "code_block", "markdown":
				line.WriteString(elem.Text)
			}
		}
		lines = append(lines, line.String())
	}
	value := strings.TrimSpace(strings.Join(lines, "\n"))
	if value == "" {
		return "", false
	}
	first := value
	if index := strings.IndexByte(first, '\n'); index >= 0 {
		first = first[:index]
	}
	if strings.HasPrefix(strings.TrimSpace(first), "FDE ") {
		return value, true
	}
	return "", false
}

// naturalTaskCandidate recognizes only sufficiently detailed bug reports that
// users commonly send without the internal FDE prefix.  Short reports still
// go through the normal conversation path so the model can ask for the
// missing command, first error, and expected result.
func naturalTaskCandidate(text string) bool {
	value := strings.ToLower(strings.TrimSpace(text))
	if value == "" || strings.HasPrefix(value, "fde ") {
		return false
	}
	issue := false
	for _, marker := range []string{
		"运行失败", "启动失败", "构建失败", "部署失败", "测试失败", "接口失败",
		"报错", "报异常", "崩溃", "无法运行", "无法启动", "无法构建", "无法部署",
		"bug", "缺陷", "修复", "改为", "修改", "添加默认", "新增功能",
	} {
		if strings.Contains(value, marker) {
			issue = true
			break
		}
	}
	if !issue {
		return false
	}
	// A task needs a project signal plus at least one concrete diagnostic or
	// expected-result field.  This prevents a bare “项目运行失败” from being
	// turned into an execution candidate before the conversation has enough
	// facts.
	project := strings.Contains(value, "项目") || strings.Contains(value, "仓库") ||
		strings.Contains(value, ".git") || strings.Contains(value, "gitlab")
	detail := false
	for _, marker := range []string{"命令", "日志", "复现", "当前", "期望", "预期", "ci", "测试", "http://", "https://"} {
		if strings.Contains(value, marker) {
			detail = true
			break
		}
	}
	return project && detail
}

type taskPerson struct {
	ID           int    `json:"id,omitempty"`
	Username     string `json:"username,omitempty"`
	Name         string `json:"name,omitempty"`
	FeishuOpenID string `json:"feishu_open_id,omitempty"`
}

type taskRoutedModule struct {
	Key           string   `json:"key,omitempty"`
	Name          string   `json:"name,omitempty"`
	OwnershipMode string   `json:"ownership_mode,omitempty"`
	Reasons       []string `json:"reasons,omitempty"`
}

type taskIntakeMeta struct {
	RequirementCode string             `json:"requirement_code,omitempty"`
	Repository      string             `json:"repository,omitempty"`
	AutoRepair      bool               `json:"auto_repair,omitempty"`
	RoutingStage    string             `json:"routing_stage,omitempty"`
	ModuleKey       string             `json:"module_key,omitempty"`
	Modules         []taskRoutedModule `json:"routed_modules,omitempty"`
	Owners          []taskPerson       `json:"routed_owners,omitempty"`
	Reviewers       []taskPerson       `json:"routed_reviewers,omitempty"`
}

type taskSpool struct {
	Envelope        taskEnvelope    `json:"envelope"`
	Operation       string          `json:"operation,omitempty"`
	Result          string          `json:"result,omitempty"`
	TaskID          string          `json:"task_id,omitempty"`
	RequirementCode string          `json:"requirement_code,omitempty"`
	Status          string          `json:"status,omitempty"`
	Summary         string          `json:"summary,omitempty"`
	Meta            *taskIntakeMeta `json:"meta,omitempty"`
	Done            bool            `json:"done"`
}

func displayTaskID(rec taskSpool) string {
	if code := strings.TrimSpace(rec.RequirementCode); code != "" {
		return code
	}
	if rec.Meta != nil {
		if code := strings.TrimSpace(rec.Meta.RequirementCode); code != "" {
			return code
		}
	}
	return strings.TrimSpace(rec.TaskID)
}

type taskRelay struct {
	mu                sync.Mutex
	endpoint, id, dir string
	key               []byte
	client            *http.Client
	wake              chan struct{}
	cancel            context.CancelFunc
	done              chan struct{}
	reply             func(context.Context, taskSpool, string) error
}

func newTaskRelay(opts map[string]any) (*taskRelay, error) {
	endpoint, _ := opts["fde_intake_url"].(string)
	if endpoint == "" {
		return nil, nil
	}
	u, err := url.Parse(endpoint)
	if err != nil || u.Scheme != "http" || u.Path != "/internal/feishu/messages" || u.RawQuery != "" || u.User != nil || u.Fragment != "" {
		return nil, fmt.Errorf("feishu: invalid intake endpoint")
	}
	productNetwork, _ := opts["fde_product_network"].(bool)
	stagingEndpoint := (u.Hostname() == "host.example.local" || u.Hostname() == "127.0.0.1") && u.Port() == "18092"
	productEndpoint := productNetwork && u.Host == "fde-feishu-intake:8000"
	if !stagingEndpoint && !productEndpoint {
		return nil, fmt.Errorf("feishu: invalid intake endpoint")
	}
	id, _ := opts["fde_relay_id"].(string)
	encoded, _ := opts["fde_relay_key"].(string)
	key, err := base64.StdEncoding.DecodeString(encoded)
	dir, _ := opts["fde_spool_dir"].(string)
	if err != nil || len(key) != 32 || id != "fde-pilot" || !filepath.IsAbs(dir) {
		return nil, fmt.Errorf("feishu: invalid intake relay configuration")
	}
	if err = os.MkdirAll(dir, 0700); err != nil {
		return nil, fmt.Errorf("feishu: create intake spool: %w", err)
	}
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() || info.Mode()&os.ModeSymlink != 0 || info.Mode().Perm()&0077 != 0 {
		return nil, fmt.Errorf("feishu: intake spool must be a private directory")
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	return &taskRelay{endpoint: endpoint, id: id, key: key, dir: dir, wake: make(chan struct{}, 1),
		client: &http.Client{Timeout: 12 * time.Second, Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}

func taskFileKey(e taskEnvelope) string {
	s := sha256.Sum256([]byte(e.AppID + "\n" + e.MessageID))
	return hex.EncodeToString(s[:])
}

func (r *taskRelay) save(name string, record taskSpool) error {
	data, err := json.Marshal(record)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(r.dir, ".pending-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err != nil {
		return err
	}
	if closeErr != nil {
		return closeErr
	}
	if err = os.Rename(f.Name(), filepath.Join(r.dir, name)); err != nil {
		return err
	}
	dir, err := os.Open(r.dir)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

func (r *taskRelay) enqueue(e taskEnvelope, operations ...string) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	name := taskFileKey(e) + ".json"
	previous, err := os.ReadFile(filepath.Join(r.dir, name))
	if err == nil {
		var old taskSpool
		if json.Unmarshal(previous, &old) != nil {
			return fmt.Errorf("feishu: corrupt intake receipt")
		}
		a, b := old.Envelope, e
		a.EventID = ""
		b.EventID = ""
		if a != b {
			return fmt.Errorf("feishu: conflicting intake message")
		}
		return nil
	}
	if !os.IsNotExist(err) {
		return fmt.Errorf("feishu: read intake receipt: %w", err)
	}
	entries, err := os.ReadDir(r.dir)
	if err != nil {
		return err
	}
	pending := 0
	total := 0
	for _, entry := range entries {
		if !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		total++
		b, err := os.ReadFile(filepath.Join(r.dir, entry.Name()))
		var rec taskSpool
		if err != nil || json.Unmarshal(b, &rec) != nil {
			return fmt.Errorf("feishu: invalid spool entry")
		}
		if !rec.Done {
			pending++
		}
	}
	if pending >= 256 || total >= 10000 {
		return fmt.Errorf("feishu: intake spool capacity reached")
	}
	operation := "intake"
	if len(operations) > 0 {
		operation = operations[0]
	}
	if operation != "intake" && operation != "status" && operation != "cancel" && operation != "result" {
		return fmt.Errorf("feishu: unknown task operation")
	}
	if err = r.save(name, taskSpool{Envelope: e, Operation: operation}); err != nil {
		return err
	}
	select {
	case r.wake <- struct{}{}:
	default:
	}
	return nil
}

func taskSignature(body []byte, key []byte, id, stamp string) string {
	digest := sha256.Sum256(body)
	mac := hmac.New(sha256.New, key)
	fmt.Fprintf(mac, "fde-feishu-v1\n%s\n%s\n%x", id, stamp, digest)
	return hex.EncodeToString(mac.Sum(nil))
}

func (r *taskRelay) submit(ctx context.Context, e taskEnvelope) (string, string, error) {
	return r.submitOperation(ctx, e, "intake")
}

func (r *taskRelay) submitOperation(ctx context.Context, e taskEnvelope, operation string) (string, string, error) {
	res, id, _, err := r.submitOperationWithMeta(ctx, e, operation)
	return res, id, err
}

func (r *taskRelay) submitOperationWithMeta(ctx context.Context, e taskEnvelope, operation string) (string, string, *taskIntakeMeta, error) {
	body, err := json.Marshal(e)
	if err != nil {
		return "", "", nil, err
	}
	stamp := strconv.FormatInt(time.Now().Unix(), 10)
	endpoint := r.endpoint
	if operation == "status" || operation == "cancel" || operation == "result" {
		endpoint = strings.TrimSuffix(endpoint, "/internal/feishu/messages") + "/internal/feishu/status"
		if operation == "cancel" {
			endpoint = strings.TrimSuffix(endpoint, "/internal/feishu/status") + "/internal/feishu/cancel"
		} else if operation == "result" {
			endpoint = strings.TrimSuffix(endpoint, "/internal/feishu/status") + "/internal/feishu/result"
		}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return "", "", nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-FDE-Relay-ID", r.id)
	req.Header.Set("X-FDE-Relay-Time", stamp)
	req.Header.Set("X-FDE-Relay-Signature", taskSignature(body, r.key, r.id, stamp))
	response, err := r.client.Do(req)
	if err != nil {
		return "", "", nil, fmt.Errorf("intake transport unavailable")
	}
	defer response.Body.Close()
	if response.StatusCode >= 400 && response.StatusCode < 500 {
		if response.StatusCode == 422 {
			data, readErr := io.ReadAll(io.LimitReader(response.Body, 4097))
			var detail struct {
				Detail string `json:"detail"`
			}
			if readErr == nil && len(data) <= 4096 && json.Unmarshal(data, &detail) == nil {
				switch detail.Detail {
				case "explicit-task-command-required", "task-content-size", "task-title-size", "task-description-size", "invalid-task-text":
					return "invalid-format", "", nil, nil
				}
			}
		}
		return "denied", "", nil, nil
	}
	if response.StatusCode != 200 {
		return "", "", nil, fmt.Errorf("intake temporarily unavailable")
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, 16385))
	if err != nil || len(data) > 16384 {
		return "", "", nil, fmt.Errorf("invalid intake receipt")
	}
	var receipt struct {
		TaskID           string             `json:"task_id"`
		RequirementCode  string             `json:"requirement_code"`
		Mode             string             `json:"mode"`
		ExecutionStarted bool               `json:"execution_started"`
		Status           string             `json:"status"`
		Replayed         bool               `json:"replayed"`
		Result           json.RawMessage    `json:"result"`
		Repository       string             `json:"repository"`
		AutoRepair       bool               `json:"auto_repair"`
		RoutingStage     string             `json:"routing_stage"`
		ModuleKey        string             `json:"module_key"`
		RoutedModules    []taskRoutedModule `json:"routed_modules"`
		RoutedOwners     []taskPerson       `json:"routed_owners"`
		RoutedReviewers  []taskPerson       `json:"routed_reviewers"`
	}
	if json.Unmarshal(data, &receipt) != nil || len(receipt.TaskID) < 4 || len(receipt.TaskID) > 64 {
		return "", "", nil, fmt.Errorf("invalid intake receipt")
	}
	reqCode := strings.TrimSpace(receipt.RequirementCode)
	if operation == "status" || operation == "cancel" || operation == "result" {
		if receipt.Status == "" {
			return "", "", nil, fmt.Errorf("invalid status receipt")
		}
		result := "status"
		if operation == "cancel" {
			result = "cancelled"
		} else if operation == "result" {
			result = "result"
		}
		if operation == "result" && len(receipt.Result) > 2048 {
			return "", "", nil, fmt.Errorf("invalid result receipt")
		}
		var opMeta *taskIntakeMeta
		if reqCode != "" {
			opMeta = &taskIntakeMeta{RequirementCode: reqCode}
		}
		return result, receipt.TaskID + "\n" + receipt.Status + "\n" + strings.TrimSpace(string(receipt.Result)), opMeta, nil
	}
	if receipt.Mode != "intake-only" || receipt.ExecutionStarted {
		return "", "", nil, fmt.Errorf("invalid intake receipt")
	}
	var meta *taskIntakeMeta
	if reqCode != "" || receipt.Repository != "" || len(receipt.RoutedOwners) > 0 || len(receipt.RoutedModules) > 0 || receipt.AutoRepair {
		meta = &taskIntakeMeta{
			RequirementCode: reqCode,
			Repository:      receipt.Repository,
			AutoRepair:      receipt.AutoRepair,
			RoutingStage:    receipt.RoutingStage,
			ModuleKey:       receipt.ModuleKey,
			Modules:         receipt.RoutedModules,
			Owners:          receipt.RoutedOwners,
			Reviewers:       receipt.RoutedReviewers,
		}
	}
	return "created", receipt.TaskID, meta, nil
}

func (r *taskRelay) drain(ctx context.Context) {
	entries, err := os.ReadDir(r.dir)
	if err != nil {
		slog.Error("feishu: intake spool read failed")
		return
	}
	for _, entry := range entries {
		if ctx.Err() != nil {
			return
		}
		if !strings.HasSuffix(entry.Name(), ".json") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(r.dir, entry.Name()))
		var rec taskSpool
		if err != nil || len(data) > 65536 || json.Unmarshal(data, &rec) != nil {
			slog.Error("feishu: invalid intake spool entry")
			continue
		}
		if rec.Done {
			continue
		}
		if time.Now().UnixMilli()-rec.Envelope.CreatedAtMS > 900000 {
			rec.Done = true
			if rec.Result == "" {
				rec.Result = "expired"
			}
			if err = r.save(entry.Name(), rec); err != nil {
				slog.Error("feishu: intake expiry persistence failed")
			}
			continue
		}
		if rec.Result == "" {
			op := rec.Operation
			if op == "" {
				op = "intake"
			}
			rec.Result, rec.TaskID, rec.Meta, err = r.submitOperationWithMeta(ctx, rec.Envelope, op)
			if rec.Meta != nil && strings.TrimSpace(rec.Meta.RequirementCode) != "" {
				rec.RequirementCode = strings.TrimSpace(rec.Meta.RequirementCode)
			}
			if rec.Result == "status" || rec.Result == "cancelled" || rec.Result == "result" {
				parts := strings.SplitN(rec.TaskID, "\n", 3)
				if len(parts) < 2 {
					slog.Error("feishu: invalid task receipt fields")
					continue
				}
				rec.TaskID, rec.Status = parts[0], parts[1]
				if rec.Result == "result" && len(parts) == 3 {
					rec.Summary = parts[2]
				}
			}
			if err != nil {
				slog.Warn("feishu: task intake retry pending")
				continue
			}
			if err = r.save(entry.Name(), rec); err != nil {
				slog.Error("feishu: intake receipt persistence failed")
				continue
			}
		}
		key := taskFileKey(rec.Envelope)
		// Retries stop within 15 minutes, inside Feishu's documented UUID window.
		if r.reply == nil || r.reply(ctx, rec, key[:32]) != nil {
			slog.Warn("feishu: task receipt reply retry pending")
			continue
		}
		rec.Done = true
		if err = r.save(entry.Name(), rec); err != nil {
			slog.Error("feishu: task reply persistence failed")
		}
	}
}

func (r *taskRelay) start(p *Platform) {
	ctx, cancel := context.WithCancel(context.Background())
	r.cancel = cancel
	r.done = make(chan struct{})
	r.reply = p.replyTaskReceipt
	go func() {
		defer close(r.done)
		ticker := time.NewTicker(5 * time.Second)
		defer ticker.Stop()
		r.drain(ctx)
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				r.drain(ctx)
			case <-r.wake:
				r.drain(ctx)
			}
		}
	}()
}

func formatFeishuPeople(people []taskPerson, useAtTags bool) string {
	if len(people) == 0 {
		return "未指定"
	}
	parts := make([]string, 0, len(people))
	for _, person := range people {
		display := strings.TrimSpace(person.Username)
		if display == "" {
			display = strings.TrimSpace(person.Name)
		}
		if display == "" && person.ID > 0 {
			display = fmt.Sprintf("UID:%d", person.ID)
		}
		if display == "" {
			continue
		}
		openID := strings.TrimSpace(person.FeishuOpenID)
		if useAtTags && strings.HasPrefix(openID, "ou_") {
			parts = append(parts, fmt.Sprintf(`<at user_id="%s">%s</at>`, openID, display))
		} else {
			parts = append(parts, "@"+display)
		}
	}
	if len(parts) == 0 {
		return "未指定"
	}
	return strings.Join(parts, " ")
}

func formatCreatedReceipt(rec taskSpool, fallback string) string {
	if rec.Meta == nil {
		return fallback
	}
	m := rec.Meta
	dispID := displayTaskID(rec)
	var lines []string
	if m.AutoRepair {
		lines = append(lines, fmt.Sprintf("🚀 已受理并进入 AI 自动修复队列：%s", dispID))
		lines = append(lines, "• 当前状态：已排队等待 AI 自动修改代码、跑测试并创建 Draft MR")
	} else {
		lines = append(lines, fmt.Sprintf("✅ 已登记任务：%s", dispID))
		lines = append(lines, "• 当前状态：仅收件登记，尚未触发 AI 自动修改（如需 AI 直接改代码并提 MR，请以「FDE 创建缺陷 FDE-AUTO <问题标题>」开头）")
	}
	if m.Repository != "" {
		lines = append(lines, "• 所属项目："+m.Repository)
	}
	if len(m.Modules) > 0 {
		modNames := make([]string, 0, len(m.Modules))
		reasons := make([]string, 0, len(m.Modules))
		for _, mod := range m.Modules {
			label := mod.Name
			if mod.Key != "" {
				label = fmt.Sprintf("%s (%s)", mod.Name, mod.Key)
			}
			modNames = append(modNames, label)
			for _, rs := range mod.Reasons {
				rs = strings.TrimSpace(rs)
				if rs != "" {
					reasons = append(reasons, rs)
				}
			}
		}
		lines = append(lines, "• 命中模块："+strings.Join(modNames, "、"))
		if len(reasons) > 0 {
			lines = append(lines, "• 匹配依据："+strings.Join(reasons, "；"))
		}
	}
	ownerStr := formatFeishuPeople(m.Owners, true)
	revStr := formatFeishuPeople(m.Reviewers, true)
	hasOpenID := false
	for _, p := range m.Owners {
		if strings.HasPrefix(strings.TrimSpace(p.FeishuOpenID), "ou_") {
			hasOpenID = true
			break
		}
	}
	if hasOpenID {
		lines = append(lines, "• 已同步负责人："+ownerStr+"（已触发飞书提醒）")
	} else {
		lines = append(lines, "• 匹配代码负责人："+ownerStr+"（提示：在后台模块卡片补充其飞书 Open ID 后可自动 @ 并私聊提醒）")
	}
	if len(m.Reviewers) > 0 {
		lines = append(lines, "• 代码审核人："+revStr)
	}
	lines = append(lines, fmt.Sprintf("• 进度查询：@我 发送「FDE 查询任务 %s」", dispID))
	lines = append(lines, fmt.Sprintf("• 取消任务：@我 发送「FDE 取消任务 %s」", dispID))
	return strings.Join(lines, "\n")
}

func (p *Platform) notifyRoutedOwnersDM(ctx context.Context, rec taskSpool) {
	if rec.Result != "created" || rec.Meta == nil || len(rec.Meta.Owners) == 0 {
		return
	}
	seen := map[string]bool{}
	modNames := make([]string, 0, len(rec.Meta.Modules))
	for _, mod := range rec.Meta.Modules {
		if mod.Name != "" {
			modNames = append(modNames, fmt.Sprintf("%s (%s)", mod.Name, mod.Key))
		}
	}
	modeLabel := "仅收件登记（待人工评估或处理）"
	if rec.Meta.AutoRepair {
		modeLabel = "已进入 AI 自动修复队列（完成后将自动指派 GitLab Draft MR 给你）"
	}
	issueText := strings.TrimSpace(strings.TrimPrefix(rec.Envelope.Text, "FDE 创建缺陷 "))
	if len([]rune(issueText)) > 180 {
		issueText = string([]rune(issueText)[:180]) + "..."
	}
	dispID := displayTaskID(rec)
	dmText := fmt.Sprintf(
		"🔔 [FDE 新任务同步提醒]\n有新问题已路由给你负责：\n• 需求单号：%s\n• 所属项目：%s\n• 命中模块：%s\n• 当前模式：%s\n• 问题描述：%s",
		dispID,
		rec.Meta.Repository,
		strings.Join(modNames, "、"),
		modeLabel,
		issueText,
	)
	payload, _ := json.Marshal(map[string]string{"text": dmText})
	for _, owner := range rec.Meta.Owners {
		openID := strings.TrimSpace(owner.FeishuOpenID)
		if !strings.HasPrefix(openID, "ou_") || openID == rec.Envelope.SenderOpenID || seen[openID] {
			continue
		}
		seen[openID] = true
		dmCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
		req := larkim.NewCreateMessageReqBuilder().
			ReceiveIdType("open_id").
			Body(larkim.NewCreateMessageReqBodyBuilder().
				ReceiveId(openID).
				MsgType("text").
				Content(string(payload)).
				Build()).
			Build()
		err := p.withFreshTenantAccessTokenRetry(dmCtx, "owner dm notify", func(client *lark.Client, opts ...larkcore.RequestOptionFunc) error {
			resp, err := client.Im.Message.Create(dmCtx, req, opts...)
			if err != nil {
				return err
			}
			if !resp.Success() {
				return fmt.Errorf("feishu owner dm code=%d", resp.Code)
			}
			return nil
		})
		cancel()
		if err != nil {
			slog.Warn("feishu: owner direct notification failed", "open_id", openID, "err", err)
		}
	}
}

func (p *Platform) replyTaskReceipt(ctx context.Context, rec taskSpool, uuid string) error {
	i18n := core.NewI18n(core.LangChinese)
	text := i18n.T(core.MsgTaskIntakeDenied)
	if rec.Result == "invalid-format" {
		text = i18n.T(core.MsgTaskIntakeInvalidFormat)
	}
	dispID := displayTaskID(rec)
	if rec.Result == "created" {
		text = formatCreatedReceipt(rec, i18n.Tf(core.MsgTaskIntakeCreated, dispID))
	}
	if rec.Result == "status" {
		statusText := strings.TrimPrefix(rec.Status, dispID+" · ")
		text = fmt.Sprintf("任务 %s 当前状态：%s。", dispID, statusText)
	}
	if rec.Result == "cancelled" {
		text = fmt.Sprintf("任务 %s 已取消，当前状态：%s。", dispID, rec.Status)
	}
	if rec.Result == "result" {
		text = fmt.Sprintf("任务 %s 当前状态：%s。结果摘要：%s", dispID, rec.Status, rec.Summary)
	}
	content, _ := json.Marshal(map[string]string{"text": text})
	body := larkim.NewReplyMessageReqBodyBuilder().MsgType("text").Content(string(content)).ReplyInThread(true).Uuid(uuid).Build()
	req := larkim.NewReplyMessageReqBuilder().MessageId(rec.Envelope.MessageID).Body(body).Build()
	err := p.withFreshTenantAccessTokenRetry(ctx, "task receipt", func(client *lark.Client, opts ...larkcore.RequestOptionFunc) error {
		response, err := client.Im.Message.Reply(ctx, req, opts...)
		if err != nil {
			return fmt.Errorf("feishu: task receipt transport error")
		}
		if !response.Success() {
			return fmt.Errorf("feishu: task receipt failed code=%d", response.Code)
		}
		return nil
	})
	if err != nil {
		return err
	}
	p.notifyRoutedOwnersDM(ctx, rec)
	return nil
}

func (p *Platform) interceptTask(event *larkim.P2MessageReceiveV1) (bool, error) {
	if event == nil || event.Event == nil || event.Event.Message == nil || event.Event.Sender == nil {
		return false, nil
	}
	msg := event.Event.Message
	if msg.Content == nil {
		return false, nil
	}
	messageType := stringValue(msg.MessageType)
	var content struct {
		Text string `json:"text"`
	}
	raw := *msg.Content
	if messageType == "text" && json.Unmarshal([]byte(raw), &content) != nil {
		return false, nil
	}
	commandRaw := raw
	if messageType == "text" {
		commandRaw = content.Text
	}
	commandText, ok := taskCommandText(messageType, commandRaw)
	if !ok {
		return false, nil
	}
	text := strings.TrimSpace(stripMentions(commandText, msg.Mentions, p.getBotOpenID()))
	candidate := commandText
	for _, mention := range msg.Mentions {
		if mention != nil && mention.Key != nil {
			candidate = strings.ReplaceAll(candidate, *mention.Key, "")
		}
	}
	trimmedCandidate := strings.TrimSpace(candidate)
	operation := ""
	if strings.HasPrefix(trimmedCandidate, "FDE 创建缺陷") {
		operation = "intake"
	} else if strings.HasPrefix(trimmedCandidate, "FDE 查询任务") {
		operation = "status"
	} else if strings.HasPrefix(trimmedCandidate, "FDE 取消任务") {
		operation = "cancel"
	} else if strings.HasPrefix(trimmedCandidate, "FDE 任务结果") {
		operation = "result"
	} else {
		return false, nil
	}
	// Commands are never passed to a model, even with malformed identity or config.
	sender := event.Event.Sender
	bot := p.getBotOpenID()
	if (!strings.HasPrefix(text, "FDE 创建缺陷") && !strings.HasPrefix(text, "FDE 查询任务") && !strings.HasPrefix(text, "FDE 取消任务") && !strings.HasPrefix(text, "FDE 任务结果")) || p.isMessageRecalled(stringValue(msg.MessageId)) {
		return true, fmt.Errorf("feishu: ambiguous or recalled task command")
	}
	if p.taskRelay == nil || event.EventV2Base == nil || event.EventV2Base.Header == nil || event.EventV2Base.Header.AppID != p.appID ||
		sender.SenderId == nil || sender.SenderId.OpenId == nil || stringValue(sender.SenderType) != "user" ||
		stringValue(msg.ChatType) != "group" || bot == "" || *sender.SenderId.OpenId == bot ||
		!isBotMentioned(msg.Mentions, bot) || !core.AllowList(p.allowFrom, *sender.SenderId.OpenId) ||
		!core.AllowList(p.allowChat, stringValue(msg.ChatId)) {
		return true, fmt.Errorf("feishu: task command identity denied")
	}
	created, err := strconv.ParseInt(stringValue(msg.CreateTime), 10, 64)
	age := time.Now().UnixMilli() - created
	if err != nil || age < 0 || age > 900000 || len([]byte(text)) > 32768 || event.EventV2Base.Header.EventID == "" || stringValue(msg.MessageId) == "" {
		return true, fmt.Errorf("feishu: invalid task command envelope")
	}
	envelope := taskEnvelope{SchemaVersion: 1, AppID: p.appID, EventID: event.EventV2Base.Header.EventID,
		MessageID: stringValue(msg.MessageId), ChatID: stringValue(msg.ChatId), SenderOpenID: *sender.SenderId.OpenId,
		BotOpenID: bot, SenderType: "user", ChatType: "group", MessageType: "text", BotMentioned: true,
		CreatedAtMS: created, RootID: stringValue(msg.RootId), ThreadID: stringValue(msg.ThreadId), Text: text}
	return true, p.taskRelay.enqueue(envelope, operation)
}

// AnswerProjectQuestion forwards non-command @mentions to the signed read-only
// project Q&A endpoint so users can ask any project/code/error question without
// creating a task or modifying any code.
func (p *Platform) AnswerProjectQuestion(ctx context.Context, msg *core.Message) (string, error) {
	if p == nil || p.taskRelay == nil || msg == nil {
		return "", fmt.Errorf("feishu: qa relay unavailable")
	}
	var chatID, messageID string
	switch rc := msg.ReplyCtx.(type) {
	case replyContext:
		chatID, messageID = rc.chatID, rc.messageID
	case *replyContext:
		if rc != nil {
			chatID, messageID = rc.chatID, rc.messageID
		}
	}
	if messageID == "" {
		messageID = msg.MessageID
	}
	bot := p.getBotOpenID()
	if chatID == "" || messageID == "" || msg.UserID == "" || bot == "" {
		return "", fmt.Errorf("feishu: incomplete qa message context")
	}
	question := strings.TrimSpace(msg.Content)
	if extra := strings.TrimSpace(msg.ExtraContent); extra != "" {
		if question != "" {
			question = question + "\n\n【引用消息】\n" + extra
		} else {
			question = extra
		}
	}
	if question == "" {
		return "", fmt.Errorf("feishu: empty question")
	}
	if runes := []rune(question); len(runes) > 3500 {
		question = string(runes[:3500]) + "..."
	}
	nowMS := time.Now().UnixMilli()
	evSum := sha256.Sum256([]byte(messageID + "|" + strconv.FormatInt(nowMS, 10)))
	env := taskEnvelope{
		SchemaVersion: 1,
		AppID:         p.appID,
		EventID:       "qa_" + hex.EncodeToString(evSum[:12]),
		MessageID:     messageID,
		ChatID:        chatID,
		SenderOpenID:  msg.UserID,
		BotOpenID:     bot,
		SenderType:    "user",
		ChatType:      "group",
		MessageType:   "text",
		BotMentioned:  true,
		CreatedAtMS:   nowMS,
		Text:          question,
	}
	body, err := json.Marshal(env)
	if err != nil {
		return "", err
	}
	r := p.taskRelay
	stamp := strconv.FormatInt(time.Now().Unix(), 10)
	endpoint := strings.TrimSuffix(r.endpoint, "/internal/feishu/messages") + "/internal/feishu/ask"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-FDE-Relay-ID", r.id)
	req.Header.Set("X-FDE-Relay-Time", stamp)
	req.Header.Set("X-FDE-Relay-Signature", taskSignature(body, r.key, r.id, stamp))
	qaClient := &http.Client{
		Timeout:   62 * time.Second,
		Transport: r.client.Transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	resp, err := qaClient.Do(req)
	if err != nil {
		return "", fmt.Errorf("feishu: qa transport error: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("feishu: qa backend status=%d", resp.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(resp.Body, 32769))
	if err != nil {
		return "", err
	}
	var out struct {
		Answer string `json:"answer"`
	}
	if err := json.Unmarshal(data, &out); err != nil || strings.TrimSpace(out.Answer) == "" {
		return "", fmt.Errorf("feishu: invalid qa response")
	}
	return strings.TrimSpace(out.Answer), nil
}
