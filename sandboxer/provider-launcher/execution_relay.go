package main

import (
	"context"
	"io"
	"net"
	"time"
)

const (
	executionAddress = "127.0.0.1:7446"
	executionPath    = providerDir + "/execution.sock"
	executionEnv     = "SAKURA_CODEX_ISOLATED_EXECUTOR"
)

// Allow a single native execution connection to the protected host endpoint.
// A lost channel cannot reconnect to an execution that may already have effects.
func serveExecutionRelay(ctx context.Context, listener net.Listener, idle time.Duration) error {
	defer listener.Close()
	stop := context.AfterFunc(ctx, func() { _ = listener.Close() })
	defer stop()
	client, err := listener.Accept()
	if err != nil {
		return err
	}
	defer client.Close()
	_ = listener.Close()
	executor, err := dialTrustedEndpoint(ctx, idle, executionPath)
	if err != nil {
		return err
	}
	return relayExecution(ctx, client, executor)
}

func relayExecution(ctx context.Context, client, executor net.Conn) error {
	closeConnections := func() {
		_ = client.Close()
		_ = executor.Close()
	}
	stop := context.AfterFunc(ctx, closeConnections)
	defer stop()
	done := make(chan error, 2)
	copyStream := func(destination, source net.Conn) {
		_, err := io.Copy(destination, source)
		done <- err
	}
	go copyStream(executor, client)
	go copyStream(client, executor)
	err := <-done
	closeConnections()
	<-done
	return err
}
