package main

import (
	"context"
	"io"
	"net"
	"testing"
	"time"
)

func TestExecutionRelayCopiesBothDirectionsAndCloses(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	app, local := net.Pipe()
	exec, remote := net.Pipe()
	defer app.Close()
	defer exec.Close()
	deadline := time.Now().Add(5 * time.Second)
	_ = app.SetDeadline(deadline)
	_ = exec.SetDeadline(deadline)
	done := make(chan error, 1)
	go func() { done <- relayExecution(ctx, local, remote) }()

	for _, exchange := range []struct {
		from, to net.Conn
		message  string
	}{
		{app, exec, "native request"},
		{exec, app, "native response"},
	} {
		if _, err := io.WriteString(exchange.from, exchange.message); err != nil {
			t.Fatal(err)
		}
		data := make([]byte, len(exchange.message))
		if _, err := io.ReadFull(exchange.to, data); err != nil || string(data) != exchange.message {
			t.Fatalf("expected %q, got %q (%v)", exchange.message, data, err)
		}
	}
	cancel()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("execution relay did not close after cancellation")
	}
	if _, err := app.Read(make([]byte, 1)); err != io.EOF {
		t.Fatalf("expected the app connection to close, got %v", err)
	}
}
