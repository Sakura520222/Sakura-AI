// sakura-provider-launcher is installed only in the dedicated runner image.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log"
	"math"
	"net"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"runtime"
	"strconv"
	"syscall"
	"time"
)

const (
	listenAddress = "127.0.0.1:7445"
	providerDir   = "/run/sakura-provider"
	providerPath  = providerDir + "/responses.sock"
	idleEnv       = "SAKURA_PROVIDER_READ_IDLE_MS"
	runnerID      = 65532
)

func parseIdle(value string) (time.Duration, error) {
	ms, err := strconv.ParseInt(value, 10, 64)
	if err != nil || ms < 1 || ms > math.MaxInt64/int64(time.Millisecond) {
		return 0, errors.New("invalid provider idle limit")
	}
	return time.Duration(ms) * time.Millisecond, nil
}

func childCommand(ctx context.Context, idle time.Duration) *exec.Cmd {
	args := []string{"app-server", "--listen", "stdio://"}
	for _, setting := range []string{
		"model_provider=\"sakura_local\"",
		"model_providers.sakura_local.name=\"Sakura managed provider\"",
		"model_providers.sakura_local.base_url=\"http://" + listenAddress + "/v1\"",
		"model_providers.sakura_local.wire_api=\"responses\"",
		"model_providers.sakura_local.requires_openai_auth=false",
		"model_providers.sakura_local.supports_websockets=false",
		"model_providers.sakura_local.request_max_retries=0",
		"model_providers.sakura_local.stream_max_retries=0",
		"model_providers.sakura_local.stream_idle_timeout_ms=" + strconv.FormatInt(idle.Milliseconds(), 10),
		"approval_policy=\"never\"",
		"sandbox_mode=\"read-only\"",
		"web_search=\"disabled\"",
	} {
		args = append(args, "-c", setting)
	}
	cmd := exec.CommandContext(ctx, "/usr/local/bin/codex", args...)
	setChildIsolation(cmd)
	cmd.Dir = "/workspace"
	cmd.Stdin, cmd.Stdout = os.Stdin, os.Stdout
	// Nil stderr maps to the null device. Only App Server stdout is JSONL.
	cmd.Env = []string{
		"HOME=/home/agent", "CODEX_HOME=/home/agent",
		"PATH=/usr/bin:/bin", "LANG=C.UTF-8", "LC_ALL=C.UTF-8", "CI=true", "TERM=dumb",
	}
	return cmd
}

func openCodeCommand(ctx context.Context, profile []byte) (*exec.Cmd, error) {
	configuration := bytes.TrimSpace(profile)
	if len(configuration) == 0 || configuration[0] != '{' || !json.Valid(configuration) {
		return nil, errors.New("invalid managed OpenCode profile")
	}
	cmd := exec.CommandContext(ctx, "/usr/local/bin/opencode", "acp",
		"--cwd", "/workspace", "--hostname", "127.0.0.1", "--port", "0", "--no-mdns")
	setChildIsolation(cmd)
	cmd.Dir = "/workspace"
	cmd.Stdin, cmd.Stdout = os.Stdin, os.Stdout
	cmd.Env = []string{
		"HOME=/home/agent",
		"XDG_CONFIG_HOME=/home/agent/.config",
		"XDG_DATA_HOME=/home/agent/.local/share",
		"XDG_STATE_HOME=/home/agent/.local/state",
		"XDG_CACHE_HOME=/home/agent/.cache",
		"PATH=/usr/bin:/bin", "LANG=C.UTF-8", "LC_ALL=C.UTF-8", "CI=true", "TERM=dumb",
		"OPENCODE_DISABLE_PROJECT_CONFIG=1",
		"OPENCODE_DISABLE_DEFAULT_PLUGINS=1",
		"OPENCODE_DISABLE_AUTOUPDATE=1",
		"OPENCODE_DISABLE_MODELS_FETCH=1",
		"OPENCODE_DISABLE_AUTOCOMPACT=1",
		"OPENCODE_DISABLE_LSP_DOWNLOAD=1",
		"OPENCODE_PERMISSION={\"*\":\"deny\"}",
		"OPENCODE_CONFIG_CONTENT=" + string(configuration),
	}
	return cmd, nil
}

func bindPeer(ctx context.Context, conn net.Conn) context.Context {
	if peer, ok := conn.(*localPeer); ok {
		return context.WithValue(ctx, clientConnKey{}, peer)
	}
	return ctx
}

func run() int {
	runOpenCode := len(os.Args) == 2 && os.Args[1] == "opencode"
	if (len(os.Args) != 1 && !runOpenCode) || checkRuntime() != nil {
		return 2
	}
	execution := os.Getenv(executionEnv)
	if execution != "" && (execution != "1" || runOpenCode) {
		return 2
	}
	idle, err := parseIdle(os.Getenv(idleEnv))
	if err != nil {
		return 2
	}
	listener, err := net.Listen("tcp4", listenAddress)
	if err != nil {
		return 2
	}
	defer listener.Close()
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	var executionDone chan error
	if execution == "1" {
		if _, err = inspectEndpoint(executionPath); err != nil {
			return 2
		}
		endpoint, err := net.Listen("tcp4", executionAddress)
		if err != nil {
			return 2
		}
		defer endpoint.Close()
		executionDone = make(chan error, 1)
		go func() { executionDone <- serveExecutionRelay(ctx, endpoint, idle) }()
	}

	route := responsesRoute
	if runOpenCode {
		route = chatCompletionsRoute
	}
	handler, closeTransport := providerHandler(idle, route)
	defer closeTransport()
	server := &http.Server{
		Handler:        handler,
		MaxHeaderBytes: 8192,
		BaseContext:    func(net.Listener) context.Context { return ctx },
		ConnContext:    bindPeer,
		ErrorLog:       log.New(io.Discard, "", 0),
	}
	server.SetKeepAlivesEnabled(false)
	defer server.Close()
	serverDone := make(chan error, 1)
	go func() { serverDone <- server.Serve(&onePeerListener{Listener: listener, idle: idle}) }()

	// On Linux the child death signal is tied to this OS thread.
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	var cmd *exec.Cmd
	if runOpenCode {
		profile, profileErr := readOpenCodeProfile()
		if profileErr != nil {
			return 2
		}
		cmd, err = openCodeCommand(ctx, profile)
		if err != nil {
			return 2
		}
	} else {
		cmd = childCommand(ctx, idle)
	}
	if err := cmd.Start(); err != nil {
		return 2
	}
	childDone := make(chan error, 1)
	go func() { childDone <- cmd.Wait() }()
	select {
	case err = <-childDone:
		if err == nil {
			return 0
		}
		var exit *exec.ExitError
		if errors.As(err, &exit) && exit.ExitCode() > 0 {
			return exit.ExitCode()
		}
		return 1
	case <-serverDone:
		cancel()
	case <-executionDone:
		cancel()
	case <-ctx.Done():
	}
	_ = server.Close()
	<-childDone
	return 1
}

func main() {
	os.Exit(run())
}
