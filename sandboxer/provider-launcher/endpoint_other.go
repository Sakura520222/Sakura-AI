//go:build !linux

package main

import (
	"context"
	"errors"
	"net"
	"os"
	"os/exec"
	"time"
)

var unsupported = errors.New("managed provider launch requires Linux")

func checkRuntime() error { return unsupported }

func readOpenCodeProfile() ([]byte, error) { return nil, unsupported }

func dialProvider(context.Context, time.Duration) (net.Conn, error) {
	return nil, unsupported
}

func inspectEndpoint(string) ([2]os.FileInfo, error) {
	return [2]os.FileInfo{}, unsupported
}

func dialTrustedEndpoint(context.Context, time.Duration, string) (net.Conn, error) {
	return nil, unsupported
}

func setChildIsolation(*exec.Cmd) {}
