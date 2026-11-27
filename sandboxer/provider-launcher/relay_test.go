package main

import (
	"bytes"
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"slices"
	"strings"
	"testing"
	"time"
)

type transportFunc func(*http.Request) (*http.Response, error)

func (f transportFunc) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func acceptedRequest() *http.Request {
	request := httptest.NewRequest(http.MethodPost, responsesRoute, strings.NewReader("{\"stream\":true}"))
	request.Host = listenAddress
	request.Header.Set("Content-Type", "application/json")
	return request
}

func TestRelayOnlyUsesOneFixedRouteAndRebuildsUpstreamHeaders(t *testing.T) {
	calls := 0
	handler := relay(&http.Client{Transport: transportFunc(func(req *http.Request) (*http.Response, error) {
		calls++
		body, err := io.ReadAll(req.Body)
		if err != nil || string(body) != "{\"stream\":true}" {
			t.Fatal("unexpected provider request body")
		}
		if req.URL.String() != "http://localhost/v1/responses" || req.Host != "localhost" {
			t.Fatal("unexpected provider destination")
		}
		if len(req.Header) != 2 || req.Header.Get("Accept") != "text/event-stream" ||
			req.Header.Get("Content-Type") != "application/json" {
			t.Fatal("relay forwarded unsupported headers")
		}
		return &http.Response{
			StatusCode: 200,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       io.NopCloser(strings.NewReader("data: fixture\n\n")),
		}, nil
	})}, responsesRoute)
	cases := []struct {
		name   string
		change func(*http.Request)
		want   int
	}{
		{"get", func(r *http.Request) { r.Method = "GET" }, 404},
		{"absolute", func(r *http.Request) { r.RequestURI = "http://example.invalid/v1/responses" }, 404},
		{"query", func(r *http.Request) { r.RequestURI += "?x=y" }, 404},
		{"models", func(r *http.Request) { r.RequestURI = "/v1/models" }, 404},
		{"host", func(r *http.Request) { r.Host = "example.invalid" }, 404},
		{"chunked", func(r *http.Request) { r.TransferEncoding = []string{"chunked"} }, 400},
		{"gzip", func(r *http.Request) { r.Header.Set("Content-Encoding", "gzip") }, 400},
		{"large", func(r *http.Request) { r.ContentLength = requestLimit + 1 }, 400},
		{"incomplete", func(r *http.Request) { r.ContentLength++ }, 400},
		{"wrong body format", func(r *http.Request) { r.Header.Set("Content-Type", "text/plain") }, 400},
		{"stripped headers", func(r *http.Request) {
			r.Header.Set("Authorization", "Bearer synthetic")
			r.Header.Set("Proxy-Authorization", "synthetic")
			r.Header.Set("X-Forwarded-Host", "example.invalid")
			r.Header.Set("X-Provider-Token", "fixture")
		}, 200},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			request := acceptedRequest()
			tc.change(request)
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, request)
			if w.Code != tc.want {
				t.Fatalf("got %d, want %d", w.Code, tc.want)
			}
			if tc.want == 200 && (w.Body.String() != "data: fixture\n\n" || !w.Flushed) {
				t.Fatal("failed to flush streamed body")
			}
		})
	}
	if calls != 1 {
		t.Fatalf("provider called %d times", calls)
	}
}

func TestRelayReturnsOnlyAdmittedUpstreamStatuses(t *testing.T) {
	for _, pair := range [][2]int{{301, 502}, {403, 502}, {400, 400}, {409, 409}, {200, 502}} {
		client := &http.Client{Transport: transportFunc(func(_ *http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: pair[0],
				Header:     http.Header{"Content-Type": {"text/html"}},
				Body:       io.NopCloser(strings.NewReader("raw private provider text")),
			}, nil
		})}
		w := httptest.NewRecorder()
		relay(client, responsesRoute).ServeHTTP(w, acceptedRequest())
		if w.Code != pair[1] || w.Body.Len() != 0 {
			t.Fatalf("unexpected result for %d", pair[0])
		}
	}
}

func TestClaudeRelayNormalizesThePinnedMessagesQuery(t *testing.T) {
	calls := 0
	client := &http.Client{Transport: transportFunc(func(req *http.Request) (*http.Response, error) {
		calls++
		if req.URL.String() != "http://localhost/v1/messages" || req.Header.Get("Authorization") != "" {
			t.Fatal("Claude request crossed the fixed Messages envelope")
		}
		return &http.Response{
			StatusCode: 200,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       io.NopCloser(strings.NewReader("event: message_stop\ndata: {}\n\n")),
		}, nil
	})}
	handler := relay(client, messagesRoute)
	for path, code := range map[string]int{
		messagesRoute: 200, messagesRoute + "?beta=true": 200,
		messagesRoute + "?beta=false": 404, messagesRoute + "?beta=true&foo=1": 404,
		responsesRoute: 404,
	} {
		req := acceptedRequest()
		req.RequestURI = path
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		if w.Code != code {
			t.Fatalf("%q returned %d, want %d", path, w.Code, code)
		}
	}
	if calls != 2 {
		t.Fatalf("Messages provider called %d times, want 2", calls)
	}
}

func TestOpenCodeRelayUsesOnlyItsChatCompletionsPath(t *testing.T) {
	calls := 0
	client := &http.Client{Transport: transportFunc(func(req *http.Request) (*http.Response, error) {
		calls++
		if req.URL.String() != "http://localhost/v1/chat/completions" ||
			req.Header.Get("Authorization") != "" || req.GetBody != nil {
			t.Fatal("OpenCode request crossed the fixed loopback envelope")
		}
		return &http.Response{
			StatusCode: 200,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       io.NopCloser(strings.NewReader("data: [DONE]\n\n")),
		}, nil
	})}
	handler := relay(client, chatCompletionsRoute)
	for _, item := range []struct {
		path string
		want int
	}{
		{responsesRoute, 404}, {chatCompletionsRoute + "?x=y", 404},
		{chatCompletionsRoute, 200},
	} {
		req := acceptedRequest()
		req.RequestURI = item.path
		req.Header.Set("Authorization", "Bearer fixture")
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		if w.Code != item.want {
			t.Fatalf("status for %s was %d, want %d", item.path, w.Code, item.want)
		}
	}
	if calls != 1 {
		t.Fatalf("expected one relay, got %d", calls)
	}
}

func TestOpenCodeCommandUsesOnlyTrustedProfileAndCleanEnvironment(t *testing.T) {
	t.Setenv("OPENAI_API_KEY", "not-for-native-process")
	profile := []byte(`{"model":"sakura/selected"}`)
	cmd, err := openCodeCommand(context.Background(), profile)
	if err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(cmd.Args, []string{
		"/usr/local/bin/opencode", "acp", "--cwd", "/workspace",
		"--hostname", "127.0.0.1", "--port", "0", "--no-mdns",
	}) || !slices.Contains(cmd.Env, "OPENCODE_CONFIG_CONTENT="+string(profile)) {
		t.Fatal("OpenCode launch did not use the fixed command and profile")
	}
	for _, item := range cmd.Env {
		if strings.HasPrefix(item, "OPENAI_API_KEY=") {
			t.Fatal("native child received ambient credentials")
		}
	}
	if _, err := openCodeCommand(context.Background(), []byte("[]")); err == nil {
		t.Fatal("an untyped profile was accepted")
	}
}

func TestRelayCapAbortsWithoutSuccessfulEOF(t *testing.T) {
	defer func() {
		if got := recover(); got != http.ErrAbortHandler {
			t.Fatal("over-bound SSE must abort HTTP framing")
		}
	}()
	stream(httptest.NewRecorder(), bytes.NewReader(make([]byte, responseLimit+1)))
}

func TestStreamDoesNotUseClientReadInactivityAsAnElapsedTimeout(t *testing.T) {
	providerR, providerW := io.Pipe()
	loopback, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	client := &http.Client{Transport: transportFunc(func(r *http.Request) (*http.Response, error) {
		return &http.Response{
			StatusCode: 200,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       providerR,
		}, nil
	})}
	srv := &http.Server{Handler: relay(client, responsesRoute), ConnContext: bindPeer}
	srv.SetKeepAlivesEnabled(false)
	done := make(chan error, 1)
	go func() { done <- srv.Serve(&onePeerListener{Listener: loopback, idle: 100 * time.Millisecond}) }()
	t.Cleanup(func() {
		_ = providerR.Close()
		_ = srv.Close()
		<-done
	})
	producer := make(chan error, 1)
	go func() {
		defer providerW.Close()
		for i := 0; i < 4; i++ {
			time.Sleep(50 * time.Millisecond)
			if _, err := io.WriteString(providerW, "data: fixture\n\n"); err != nil {
				producer <- err
				return
			}
		}
		producer <- nil
	}()
	request, err := http.NewRequest(http.MethodPost, "http://"+loopback.Addr().String()+responsesRoute, strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	request.Host = listenAddress
	request.Header.Set("Content-Type", "application/json")
	response, err := (&http.Client{Timeout: 5 * time.Second}).Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	body, err := io.ReadAll(response.Body)
	if err != nil || response.StatusCode != 200 || strings.Count(string(body), "data: fixture") != 4 {
		t.Fatalf("incremental stream was interrupted, status=%d err=%v len=%d", response.StatusCode, err, len(body))
	}
	if err = <-producer; err != nil {
		t.Fatal(err)
	}
}

func TestSilentSocketReadsTimeOut(t *testing.T) {
	left, right := net.Pipe()
	defer left.Close()
	defer right.Close()
	_, err := (idleConn{left, 20 * time.Millisecond}).Read(make([]byte, 1))
	networkError, ok := err.(net.Error)
	if !ok || !networkError.Timeout() {
		t.Fatalf("expected idle timeout, got %v", err)
	}
}

func TestChildGetsOnlyFixedProtocolArgvAndEnvironment(t *testing.T) {
	t.Setenv("OPENAI_API_KEY", "synthetic-unforwarded")
	t.Setenv("HTTP_PROXY", "http://example.invalid")
	cmd := childCommand(context.Background(), 20*time.Second)
	if cmd.Path != "/usr/local/bin/codex" || cmd.Dir != "/workspace" ||
		!slices.Equal(cmd.Args[1:4], []string{"app-server", "--listen", "stdio://"}) ||
		cmd.Stdin != os.Stdin || cmd.Stdout != os.Stdout || cmd.Stderr != nil {
		t.Fatal("unexpected executable or stdio")
	}
	arguments := strings.Join(cmd.Args, " ")
	for _, field := range []string{
		"http://127.0.0.1:7445/v1",
		"wire_api=\"responses\"",
		"requires_openai_auth=false",
		"supports_websockets=false",
		"request_max_retries=0",
		"stream_max_retries=0",
		"stream_idle_timeout_ms=20000",
	} {
		if !strings.Contains(arguments, field) {
			t.Fatal("missing fixed provider setting")
		}
	}
	if !slices.Contains(cmd.Env, "CODEX_HOME=/home/agent") {
		t.Fatal("launcher requires the existing dedicated tmpfs as Codex home")
	}
	if strings.Contains(strings.Join(cmd.Env, " "), "synthetic-unforwarded") || strings.Contains(strings.Join(cmd.Env, " "), "HTTP_PROXY") {
		t.Fatal("launcher inherited host auth or proxy")
	}
}

func TestIdleConfigurationRejectsInvalidValues(t *testing.T) {
	for _, bad := range []string{"", "0", "-1", "1.5", "invalid", "99999999999999999999"} {
		if _, err := parseIdle(bad); err == nil {
			t.Fatalf("accepted invalid idle value %q", bad)
		}
	}
	limit, err := parseIdle("25")
	if err != nil || limit != 25*time.Millisecond {
		t.Fatal("invalid duration conversion")
	}
	if _, err = parseIdle("9223372036854775807"); err == nil {
		t.Fatal("duration overflow accepted")
	}
}
