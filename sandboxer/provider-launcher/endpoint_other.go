//go:build !linux

package main

import (
	"context"
	"errors"
	"net"
	"os/exec"
	"time"
)

var unsupported = errors.New("managed provider launch requires Linux")

func checkRuntime() error { return unsupported }

func readOpenCodeProfile() ([]byte, error) { return nil, unsupported }

func dialProvider(context.Context, time.Duration) (net.Conn, error) {
	return nil, unsupported
}

func setChildIsolation(*exec.Cmd) {}
