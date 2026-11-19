//go:build linux

package main

import (
	"context"
	"errors"
	"net"
	"os"
	"os/exec"
	"syscall"
	"time"
)

func checkRuntime() error {
	if os.Geteuid() != runnerID || os.Getegid() != runnerID {
		return errors.New("managed launcher requires the fixed runner identity")
	}
	interfaces, err := net.Interfaces()
	if err != nil || len(interfaces) != 1 || interfaces[0].Flags&net.FlagLoopback == 0 {
		return errors.New("managed launcher requires a loopback-only network namespace")
	}
	_, err = inspectEndpoint()
	return err
}

func inspectEndpoint() ([2]os.FileInfo, error) {
	var paths [2]os.FileInfo
	directory, err := os.Lstat(providerDir)
	if err != nil {
		return paths, err
	}
	endpoint, err := os.Lstat(providerPath)
	if err != nil {
		return paths, err
	}
	directoryOwner, isDirectoryStat := directory.Sys().(*syscall.Stat_t)
	endpointOwner, isEndpointStat := endpoint.Sys().(*syscall.Stat_t)
	if !isDirectoryStat || !isEndpointStat || !directory.IsDir() ||
		directory.Mode().Perm() != 0710 || directoryOwner.Uid != 0 || directoryOwner.Gid != runnerID ||
		endpoint.Mode() != os.ModeSocket|0660 || endpointOwner.Uid != 0 || endpointOwner.Gid != runnerID {
		return paths, errors.New("managed provider endpoint identity is invalid")
	}
	return [2]os.FileInfo{directory, endpoint}, nil
}

func dialProvider(ctx context.Context, idle time.Duration) (net.Conn, error) {
	before, err := inspectEndpoint()
	if err != nil {
		return nil, err
	}
	conn, err := (&net.Dialer{Timeout: idle}).DialContext(ctx, "unix", providerPath)
	if err != nil {
		return nil, err
	}
	after, err := inspectEndpoint()
	if err != nil || !os.SameFile(before[0], after[0]) || !os.SameFile(before[1], after[1]) {
		_ = conn.Close()
		return nil, errors.New("managed provider endpoint changed")
	}
	if err = verifyServerPeer(conn.(*net.UnixConn)); err != nil {
		_ = conn.Close()
		return nil, err
	}
	return conn, nil
}

func verifyServerPeer(conn *net.UnixConn) error {
	raw, err := conn.SyscallConn()
	if err != nil {
		return err
	}
	var peerErr error
	err = raw.Control(func(fd uintptr) {
		peer, credentialErr := syscall.GetsockoptUcred(int(fd), syscall.SOL_SOCKET, syscall.SO_PEERCRED)
		if credentialErr != nil || peer.Uid != 0 {
			peerErr = errors.New("managed provider peer is not the daemon")
		}
	})
	if err != nil {
		return err
	}
	return peerErr
}

func setChildIsolation(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Pdeathsig: syscall.SIGKILL}
}
